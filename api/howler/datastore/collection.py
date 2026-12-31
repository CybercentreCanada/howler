from __future__ import annotations

import json
import logging
import math
import re
import sys
import time
import typing
import warnings
from collections.abc import Callable, Sequence
from collections.abc import Mapping as ABCMapping
from copy import deepcopy
from os import environ
from random import random
from typing import Any, Generic, Literal, TypeVar, cast, overload

import elasticsearch
from datemath import dm
from datemath.helpers import DateMathException
from elasticsearch import dsl
from opentelemetry import trace
from pydantic import BaseModel, TypeAdapter

from howler.common.exceptions import HowlerRuntimeError, HowlerValueError, NonRecoverableError
from howler.common.loader import DATASTORE_INDEX_PREFIX
from howler.common.logging.format import HWL_DATE_FORMAT, HWL_LOG_FORMAT
from howler.datastore.bulk import ElasticBulkPlan
from howler.datastore.exceptions import (
    DataStoreException,
    HowlerScanError,
    MultiKeyError,
    SearchException,
    SearchRetryException,
    VersionConflictException,
)
from howler.datastore.ilm_contract import ilm_policy, normalized_field_mapping
from howler.datastore.support.elastic import error_message, response_body, total_hits_value
from howler.datastore.types import AggSearchResult, SearchResult
from howler.datastore.utils import expand_field_patterns
from howler.models import (
    HowlerESModel,
    construct_partial,
    flat_to_nested,
    partial_primitives,
    schema,
    validate_field_value,
)
from howler.models.fields import mapping_key_sanitizer
from howler.models.registry import BANNED_FIELDS as MODEL_BANNED_FIELDS
from howler.models.registry import field_metadata, model_registry
from howler.utils.chunk import chunk
from howler.utils.compat import Self
from howler.utils.dict_utils import prune, recursive_update

if typing.TYPE_CHECKING:
    from howler.config_models import ILMConfig, ILMIndexConfig
    from howler.models.registry import FieldDefinition

    from .operations import OdmUpdateOperation
    from .store import ESStore
    from .types import FieldDescription


TRANSPORT_TIMEOUT = int(environ.get("HWL_DATASTORE_TRANSPORT_TIMEOUT", "10"))

logger = logging.getLogger("howler.api.datastore")
logger.setLevel(logging.INFO)
console = logging.StreamHandler()
console.setLevel(logging.INFO)
console.setFormatter(logging.Formatter(HWL_LOG_FORMAT, HWL_DATE_FORMAT))
logger.addHandler(console)

tracer = trace.get_tracer(__name__)

ModelType = TypeVar("ModelType", bound=HowlerESModel)
_R = TypeVar("_R")


write_block_settings = {"index.blocks.write": True}
write_unblock_settings = {"index.blocks.write": None}

# A token value to represent a document not existing. Its a string to match the
# type used for version values. Any string will do as long as it never matches
# a real version string.
CREATE_TOKEN = "create"  # noqa: S105
ACCESS_FIELDS = (
    "__access_lvl__",
    "__access_req__",
    "__access_grp1__",
    "__access_grp2__",
)


def _response_metadata(result: dict[str, Any], *, doc_id: str | None = None) -> dict[str, Any]:
    return {
        name: value
        for name, value in {
            "id": doc_id if doc_id is not None else result.get("_id"),
            "index": result.get("_index"),
            "primary_term": result.get("_primary_term"),
            "seq_no": result.get("_seq_no"),
            "version": result.get("_version"),
            "score": result.get("_score"),
        }.items()
        if value is not None
    }


def _strip_lists(model: type[BaseModel], data: dict[str, Any]) -> dict[str, Any]:
    """Elasticsearch returns everything as lists, regardless of whether
    we want the field to be multi-valued or not. This method uses the model's
    knowledge of what should or should not have multiple values to fix the data.
    """
    if not data:
        return {}
    fields = model_registry.flat_field_view(model)
    normalized: dict[str, Any] = {}
    for key, value in data.items():
        definition = fields.get(key)
        if isinstance(value, list) and not (definition is not None and definition.multivalued):
            normalized[key] = value[0] if value else None
        else:
            normalized[key] = value
    return flat_to_nested(normalized)


def sort_str(sort_dicts):
    if sort_dicts is None:
        return sort_dicts

    sort_list = [f"{key}:{val}" for d in sort_dicts for key, val in d.items()]
    return ",".join(sort_list)


def parse_sort(sort, ret_list=True):
    """This function tries to do two things at once:
    - convert AL sort syntax to elastic,
    - convert any sorts on the key _id to _id_
    """
    if sort is None:
        return sort

    if isinstance(sort, list):
        return [parse_sort(row, ret_list=False) for row in sort]
    elif isinstance(sort, dict):
        return {("id" if key == "_id" else key): value for key, value in sort.items()}

    parts = sort.split(" ")
    if len(parts) == 1:
        if parts == "_id":
            if ret_list:
                return ["id"]
            return "id"
        if ret_list:
            return [parts]
        return parts
    elif len(parts) == 2:
        if parts[1] not in ["asc", "desc"]:
            raise SearchException("Unknown sort parameter " + sort)
        if parts[0] == "_id":
            if ret_list:
                return [{"id": parts[1]}]
            return {"id": parts[1]}
        if ret_list:
            return [{parts[0]: parts[1]}]
        return {parts[0]: parts[1]}
    raise SearchException("Unknown sort parameter " + sort)


def _complete_eql_response(response: object) -> dict[str, Any]:
    """Normalize an EQL response and reject running/partial result sets."""
    result = response_body(response)
    shards: Any = result.get("_shards")
    failed_shards = False
    if isinstance(shards, typing.Mapping):
        counts = cast("ABCMapping[str, Any]", shards)
        failed_shards = (
            bool(counts.get("failed", 0))
            or bool(counts.get("failures"))
            or (
                bool(counts.get("total"))
                and int(counts.get("successful", 0) or 0) + int(counts.get("skipped", 0) or 0)
                < int(counts.get("total", 0) or 0)
            )
        )
    if (
        result.get("is_running")
        or result.get("is_partial")
        or result.get("timed_out")
        or result.get("shard_failures")
        or failed_shards
    ):
        raise SearchException("Elasticsearch returned an incomplete EQL result.")
    return result


class ESCollection(Generic[ModelType]):
    DEFAULT_OFFSET = 0
    DEFAULT_ROW_SIZE = 25
    DEFAULT_SEARCH_FIELD = "__text__"
    DEFAULT_SORT = [{"_id": "asc"}]
    FIELD_SANITIZER = re.compile("^[a-z][a-z0-9_\\-.]+$")
    MAX_GROUP_LIMIT = 10
    MAX_FACET_LIMIT = 100
    MAX_RETRY_BACKOFF = 10
    # Bulk item results that mean the document was created or changed ("noop" and "deleted" don't count).
    BULK_WRITE_RESULTS = frozenset({"created", "updated"})
    MAX_SEARCH_ROWS = 500
    RETRY_NONE = 0
    RETRY_INFINITY = -1
    SCROLL_TIMEOUT = "5m"
    TASK_POLL_TIMEOUT = 3600.0
    TASK_POLL_INTERVAL = 0.5
    MAX_VERSION_CONFLICT_ATTEMPTS = 3
    ILM_ALIAS_REFRESH_INTERVAL = 5.0
    UPDATE_SET = "SET"
    UPDATE_INC = "INC"
    UPDATE_DEC = "DEC"
    UPDATE_MAX = "MAX"
    UPDATE_MIN = "MIN"
    UPDATE_APPEND = "APPEND"
    UPDATE_APPEND_IF_MISSING = "APPEND_IF_MISSING"
    UPDATE_REMOVE = "REMOVE"
    UPDATE_DELETE = "DELETE"
    UPDATE_OPERATIONS = [
        UPDATE_APPEND,
        UPDATE_APPEND_IF_MISSING,
        UPDATE_DEC,
        UPDATE_INC,
        UPDATE_MAX,
        UPDATE_MIN,
        UPDATE_REMOVE,
        UPDATE_SET,
        UPDATE_DELETE,
    ]
    LIST_ITEM_OPERATIONS = frozenset({UPDATE_APPEND, UPDATE_APPEND_IF_MISSING, UPDATE_REMOVE})
    DEFAULT_SEARCH_VALUES: dict[str, typing.Any] = {
        "timeout": None,
        "field_list": None,
        "facet_active": False,
        "facet_mincount": 1,
        "facet_fields": [],
        "stats_active": False,
        "stats_fields": [],
        "field_script": None,
        "filters": [],
        "group_active": False,
        "group_field": None,
        "group_sort": None,
        "group_limit": 1,
        "histogram_active": False,
        "histogram_field": None,
        "histogram_type": None,
        "histogram_gap": None,
        "histogram_mincount": 1,
        "histogram_start": None,
        "histogram_end": None,
        "start": 0,
        "rows": DEFAULT_ROW_SIZE,
        "query": "*",
        "sort": DEFAULT_SORT,
        "df": None,
        "script_fields": [],
        "aggregations": None,
    }
    IGNORE_ENSURE_COLLECTION: bool = False
    ENSURE_COLLECTION_WARNED: bool = False
    CUSTOM_AGG_PREFIX: str = "_custom_agg__"

    def __init__(
        self: Self,
        datastore: ESStore,
        name: str,
        model_class: Any = None,
        validate: bool = True,
        max_attempts: int = 10,
        ilm_config: ILMIndexConfig | None = None,
    ):
        self.replicas = int(
            environ.get(
                f"ELASTIC_{name.upper()}_REPLICAS",
                environ.get("ELASTIC_DEFAULT_REPLICAS", 0),
            )
        )
        self.shards = int(environ.get(f"ELASTIC_{name.upper()}_SHARDS", environ.get("ELASTIC_DEFAULT_SHARDS", 1)))
        self._index_list: list[str] = []
        self._ilm_alias_indices: list[str] = []
        self._ilm_alias_refreshed_at: float | None = None

        self.datastore = datastore
        self.name = f"{DATASTORE_INDEX_PREFIX}-{name}"
        self.ilm_config: Any = ilm_config
        self.index_name = f"{self.name}_hot"
        self.model_class: type[ModelType] | None = model_class
        if model_class is not None and not (isinstance(model_class, type) and issubclass(model_class, BaseModel)):
            raise TypeError("Collection models must be Pydantic models")
        self.validate = validate
        self.max_attempts = max_attempts

        if not ESCollection.IGNORE_ENSURE_COLLECTION:
            self._ensure_collection()
        elif "pytest" not in sys.modules and not ESCollection.ENSURE_COLLECTION_WARNED:
            logger.warning("Skipping ensure collection! This is dangerous. Waiting five seconds before continuing.")
            time.sleep(5)
            ESCollection.ENSURE_COLLECTION_WARNED = True

        self.stored_fields: dict[str, FieldDefinition] = {}
        if model_class:
            for name, definition in model_registry.flat_field_view(model_class).items():
                if definition.metadata is not None and definition.metadata.store:
                    self.stored_fields[name] = definition

    @property
    def index_list_full(self):
        """Return every physical index for this collection, newest ILM index first.

        Maintenance operations that must visit historical rollover indexes should use this
        property. The active index is included even when no ILM rollover index exists.
        """
        if not self._index_list:
            self._index_list = self._get_ilm_index_names()

        return list(dict.fromkeys([self.index_name, *sorted(self._index_list, reverse=True)]))

    @property
    def index_list(self):
        """Return the active physical write index for this collection.

        Historical ILM rollover indexes are intentionally excluded. ILM-aware bulk plans
        use the write alias and resolve existing documents to their rollover index instead.
        """
        return [self.index_name]

    def _get_ilm_index_names(self) -> list[str]:
        """Return physical ILM rollover indexes, excluding temporary maintenance indexes."""
        try:
            indices = self.datastore.client.indices.get(index=f"{self.name}-0*", ignore_unavailable=True)
        except elasticsearch.exceptions.NotFoundError:
            return []

        index_pattern = re.compile(rf"^{re.escape(self.name)}-\d{{6}}$")
        return sorted(index for index in indices if index_pattern.fullmatch(index))

    def _refresh_ilm_index_name(self):
        """Set ``index_name`` to the latest existing ILM index, when one exists."""
        if not self.ilm_config:
            return

        ilm_indices = self._get_ilm_index_names()

        if ilm_indices:
            self._index_list = ilm_indices
            self.index_name = ilm_indices[-1]

    def scan_with_retry(
        self: Self,
        query,
        sort=None,
        source=None,
        index=None,
        scroll="5m",
        size=1000,
        request_timeout=None,
        stored_fields: str | list[str] | None = None,
    ):
        if index is None:
            index = self.index_name

        client = self.datastore.client
        if request_timeout is not None:
            client = client.options(request_timeout=request_timeout)

        extra_args: dict[str, Any] = {} if stored_fields is None else {"stored_fields": stored_fields}

        # initial search
        resp = self.with_retries(
            client.search,
            index=index,
            query=query,
            scroll=scroll,
            size=size,
            sort=sort,
            _source=source,
            **extra_args,
        )
        scroll_id = resp.get("_scroll_id")

        try:
            while True:
                # Default to 0 if the value isn't included in the response
                shards = resp.get("_shards", {})
                shards_successful = shards.get("successful", 0)
                shards_skipped = shards.get("skipped", 0)
                shards_failed = shards.get("failed", 0)
                shards_total = shards.get("total", 0)

                # check if we have any errors
                if resp.get("timed_out") or shards_failed > 0 or (shards_successful + shards_skipped) < shards_total:
                    shards_message = (
                        f"{scroll_id}: Scroll request timed out or only succeeded on {shards_successful} "
                        f"(+{shards_skipped} skipped, {shards_failed} failed) shards out of {shards_total}."
                    )
                    raise HowlerScanError(shards_message)

                hits = resp["hits"]["hits"]
                if not scroll_id or not hits:
                    break

                yield from hits
                resp = self.with_retries(self.datastore.client.scroll, scroll_id=scroll_id, scroll=scroll)
                scroll_id = resp.get("_scroll_id")

        finally:
            if scroll_id:
                try:
                    resp = self.with_retries(
                        self.datastore.client.clear_scroll,
                        scroll_id=[scroll_id],
                    )
                    if not resp.get("succeeded", False):
                        logger.warning(
                            f"Could not clear scroll ID {scroll_id}, there is potential "
                            "memory leak in your Elastic cluster..."
                        )
                except elasticsearch.exceptions.NotFoundError:
                    pass

    def with_retries(
        self: Self, func: Callable[..., _R], *args: Any, raise_conflicts: bool = False, **kwargs: Any
    ) -> _R:
        """This function performs the passed function with the given args and kwargs and reconnect if it fails

        :return: return the output of the function passed
        """
        retries = 0

        while True:
            if retries >= self.max_attempts:
                raise HowlerRuntimeError(f"Maximum of {self.max_attempts} retries reached. Aborting ES connection")

            try:
                ret_val = func(*args, **kwargs)

                if retries:
                    logger.info("Reconnected to elasticsearch!")

                return ret_val
            except elasticsearch.exceptions.NotFoundError as e:
                error_str = str(e)
                if "index_not_found_exception" in error_str:
                    time.sleep(min(retries, self.MAX_RETRY_BACKOFF))
                    logger.debug("The index does not exist. Trying to recreate it...")
                    self._ensure_collection()
                    self.datastore.connection_reset()
                    retries += 1
                elif "illegal_index_shard_state_exception" in error_str:
                    logger.warning("Looks like index %s shard is still recovering, retrying...", self.name)
                    time.sleep(min(retries, self.MAX_RETRY_BACKOFF))
                    self.datastore.connection_reset()
                    retries += 1
                else:
                    raise

            except elasticsearch.exceptions.ConflictError as ce:
                if raise_conflicts:
                    # De-sync potential treads trying to write to the index
                    time.sleep(random() * 0.1)  # noqa: S311
                    raise VersionConflictException(str(ce))

                time.sleep(min(retries, self.MAX_RETRY_BACKOFF))
                self.datastore.connection_reset()
                retries += 1

            except elasticsearch.exceptions.ConnectionTimeout:
                logger.warning(
                    f"Elasticsearch connection timeout, server(s): "
                    f"{' | '.join(self.datastore.get_hosts(safe=True))}"
                    f", retrying {getattr(func, '__name__', repr(func))}..."
                )
                time.sleep(min(retries, self.MAX_RETRY_BACKOFF))
                self.datastore.connection_reset()
                retries += 1

            except (
                SearchRetryException,
                elasticsearch.exceptions.ConnectionError,
                elasticsearch.exceptions.AuthenticationException,
            ) as e:
                if not isinstance(e, SearchRetryException):
                    logger.exception(
                        f"No connection to Elasticsearch server(s): "
                        f"{' | '.join(self.datastore.get_hosts(safe=True))}"
                        f", because [{str(e)}] retrying {getattr(func, '__name__', repr(func))}..."  # noqa: TRY401
                    )

                time.sleep(min(retries, self.MAX_RETRY_BACKOFF))
                self.datastore.connection_reset()
                retries += 1

            except elasticsearch.exceptions.ApiError as e:
                if e.status_code == 503:
                    logger.warning("Looks like index %s is not ready yet, retrying...", self.name)
                    time.sleep(min(retries, self.MAX_RETRY_BACKOFF))
                    self.datastore.connection_reset()
                    retries += 1
                elif e.status_code == 429:
                    logger.warning(
                        f"Elasticsearch is too busy to perform the requested task on index {self.name}, retrying..."
                    )
                    time.sleep(min(retries, self.MAX_RETRY_BACKOFF))
                    self.datastore.connection_reset()
                    retries += 1
                elif e.status_code == 403:
                    logger.warning(
                        "Elasticsearch cluster is preventing writing operations on index %s, retrying...",
                        self.name,
                    )
                    time.sleep(min(retries, self.MAX_RETRY_BACKOFF))
                    self.datastore.connection_reset()
                    retries += 1

                else:
                    raise

    @staticmethod
    def _get_error_reason(error: elasticsearch.ApiError | elasticsearch.TransportError) -> str:
        """Return the root cause reported by Elasticsearch, or the error text when there is none."""
        if not isinstance(error, elasticsearch.ApiError):
            return str(error)

        try:
            return error.info["error"]["root_cause"][0]["reason"]
        except (KeyError, IndexError, TypeError):
            return str(error)

    @staticmethod
    def _task_response_mapping(response, description: str) -> ABCMapping:
        """Return an Elasticsearch response body as a mapping."""
        if isinstance(response, ABCMapping):
            return response

        body = getattr(response, "body", None)
        if isinstance(body, ABCMapping):
            return body

        raise DataStoreException(f"Elasticsearch {description} returned a malformed response.")

    @staticmethod
    def _task_duration(name: str, default: float) -> float:
        value = environ.get(name, str(default))
        try:
            duration = float(value)
        except ValueError as error:
            raise DataStoreException(f"{name} must be a non-negative number, got {value!r}") from error
        if not math.isfinite(duration) or duration < 0:
            raise DataStoreException(f"{name} must be a non-negative number, got {value!r}")
        return duration

    def _get_task_results(self: Self, task, strict=True):
        """Wait for an asynchronous Elasticsearch task to return a final response."""
        task_response = self._task_response_mapping(task, "task submission")
        if not isinstance(task_response.get("task"), str) or not task_response["task"]:
            raise DataStoreException("Elasticsearch did not return a valid task identifier.")

        task_id = task_response["task"]
        poll_timeout = self._task_duration("HWL_DATASTORE_TASK_POLL_TIMEOUT", self.TASK_POLL_TIMEOUT)
        poll_interval = self._task_duration("HWL_DATASTORE_TASK_POLL_INTERVAL", self.TASK_POLL_INTERVAL)
        deadline = time.monotonic() + poll_timeout
        while True:
            if time.monotonic() >= deadline:
                raise HowlerRuntimeError(f"Timed out waiting for Elasticsearch task {task_id} to complete.")

            result = self._task_response_mapping(
                self.with_retries(
                    self.datastore.client.tasks.get,
                    task_id=task_id,
                    wait_for_completion=False,
                ),
                f"task {task_id}",
            )
            if "error" in result and result["error"] is not None:
                raise DataStoreException(f"Elasticsearch task {task_id} failed: {result['error']!r}")
            if result.get("completed") is False:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise HowlerRuntimeError(f"Timed out waiting for Elasticsearch task {task_id} to complete.")
                time.sleep(min(poll_interval, remaining))
                continue
            if result.get("completed") is not True:
                raise DataStoreException(f"Elasticsearch task {task_id} did not report a completion state.")

            response = result.get("response")
            if not isinstance(response, ABCMapping):
                raise DataStoreException(f"Elasticsearch task {task_id} completed without a valid response.")
            response = dict(response)
            if strict:
                if response.get("timed_out") is not False:
                    raise DataStoreException(f"Elasticsearch task {task_id} returned a timeout result.")
                failures = response.get("failures")
                if not isinstance(failures, list):
                    raise DataStoreException(f"Elasticsearch task {task_id} returned an invalid failures list.")
                if failures:
                    raise DataStoreException(f"Elasticsearch task {task_id} reported failures: {failures!r}")
            return response

    @staticmethod
    def _normalize_query_refresh(refresh):
        if refresh is None or isinstance(refresh, bool):
            return refresh
        if isinstance(refresh, str):
            normalized = refresh.lower()
            if normalized == "true":
                return True
            if normalized == "false":
                return False
            if normalized == "wait_for":
                return True
        raise DataStoreException(f"Invalid refresh value for an Elasticsearch query operation: {refresh!r}")

    @staticmethod
    def _validate_async_query_result(result, count_field: str) -> dict[str, Any]:
        result = ESCollection._task_response_mapping(result, "query task")
        if result.get("error") is not None:
            raise DataStoreException(f"Elasticsearch query task failed: {result['error']!r}")
        if result.get("timed_out") is not False:
            if result.get("timed_out") is True:
                raise DataStoreException("Elasticsearch query task timed out.")
            raise DataStoreException("Elasticsearch query task did not report whether it timed out.")

        failures = result.get("failures")
        if not isinstance(failures, list):
            raise DataStoreException("Elasticsearch query task did not return a valid failures list.")
        if failures:
            raise DataStoreException(f"Elasticsearch query task reported failures: {failures!r}")

        validated_result = dict(result)
        for field_name in (count_field, "version_conflicts"):
            value = validated_result.get(field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise DataStoreException(f"Elasticsearch query task returned an invalid {field_name} value.")

        return validated_result

    def _run_async_query(self, operation, operation_name: str, count_field: str, **kwargs):
        refresh = self._normalize_query_refresh(kwargs.pop("refresh", None))
        if self.MAX_VERSION_CONFLICT_ATTEMPTS < 1:
            raise DataStoreException("MAX_VERSION_CONFLICT_ATTEMPTS must be at least one.")

        affected_documents = 0
        for _ in range(self.MAX_VERSION_CONFLICT_ATTEMPTS):
            task = self.with_retries(
                operation,
                **kwargs,
                wait_for_completion=False,
                conflicts="proceed",
                refresh=refresh,
            )
            result = self._validate_async_query_result(self._get_task_results(task, strict=True), count_field)
            affected_documents += result[count_field]
            if result["version_conflicts"] == 0:
                result[count_field] = affected_documents
                return result

        raise DataStoreException(
            f"Elasticsearch {operation_name} did not complete after "
            f"{self.MAX_VERSION_CONFLICT_ATTEMPTS} version-conflict attempt(s)."
        )

    def _get_current_alias(self: Self, index: str) -> str | None:
        if self.with_retries(self.datastore.client.indices.exists_alias, name=index):
            return next(
                iter(self.with_retries(self.datastore.client.indices.get_alias, index=index)),
                None,
            )

        return None

    def _wait_for_status(self: Self, index: str, min_status: str = "yellow"):
        status_ok = False
        while not status_ok:
            try:
                res = self.datastore.client.cluster.health(index=index, timeout="5s", wait_for_status=min_status)
                status_ok = not res["timed_out"]
                if not status_ok:
                    # Elasticsearch 8+ reports health timeouts as HTTP 200 with timed_out=true.
                    logger.warning("Waiting for index %s to get to status %s...", index, min_status)
            except elasticsearch.exceptions.ApiError as e:
                if e.status_code == 408:
                    logger.warning("Waiting for index %s to get to status %s...", index, min_status)
                else:
                    raise

    def _safe_index_copy(
        self: Self,
        copy_function: Any,
        src: str,
        target: str,
        settings: dict[str, Any] | None = None,
        min_status: str = "yellow",
        request_timeout: int = 60,
    ):
        options_client = self.datastore.client.options(request_timeout=request_timeout)
        timed_function = getattr(options_client.indices, copy_function.__name__)
        ret = timed_function(index=src, target=target, settings=settings)
        if not ret["acknowledged"]:
            raise DataStoreException(f"Failed to create index {target} from {src}.")

        self._wait_for_status(target, min_status=min_status)

    def _delete_async(self: Self, index, query, max_docs=None, sort=None, refresh=None):
        return self._run_async_query(
            self.datastore.client.delete_by_query,
            "delete-by-query",
            "deleted",
            index=index,
            query=query,
            sort=sort,
            max_docs=max_docs,
            refresh=refresh,
        )

    def _update_async(self: Self, index, script, query, max_docs=None, refresh=None):
        return self._run_async_query(
            self.datastore.client.update_by_query,
            "update-by-query",
            "updated",
            index=index,
            script=script,
            query=query,
            max_docs=max_docs,
            refresh=refresh,
        )

    def bulk(self: Self, operations: ElasticBulkPlan, refresh: str | None = None):
        """
        Execute a bulk plan.

        The plan's ``written_ids`` is reset, then filled with the ID of every document that a
        successful item created, replaced or updated (each ID once, in order). Failed, deleted
        and no-op items aren't included. The plan is split into several requests; if one of them
        raises, ``written_ids`` still holds the records the earlier requests wrote.

        :return: True if the operation completed without errors
        """
        operations.written_ids = []
        written: set[str] = set()

        has_errors = False
        for operation_batch in operations.get_plan_batches():
            response = response_body(
                self.with_retries(self.datastore.client.bulk, operations=operation_batch, refresh=refresh)
            )

            for item in response.get("items", []):
                for action, result in item.items():
                    error = result.get("error")
                    if error:
                        logger.error(
                            "Bulk %s failed for index %s document %s (status %s): %s",
                            action,
                            result.get("_index"),
                            result.get("_id"),
                            result.get("status"),
                            error,
                        )
                    elif result.get("result") in self.BULK_WRITE_RESULTS and result.get("_id") not in written:
                        written.add(result["_id"])
                        operations.written_ids.append(result["_id"])

            if response["errors"]:
                has_errors = True

        return not has_errors

    def get_bulk_plan(self):
        """
        Create a BulkPlan tailored for the current datastore

        :return: The BulkPlan object
        """
        if self.ilm_config:
            return ElasticBulkPlan([self.name], self.model_class, document_locations=self._locate_ilm_documents)
        return ElasticBulkPlan(self.index_list, self.model_class)

    def get_overwrite_targets(self: Self, key_list: Sequence[str]) -> dict[str, str]:
        """Find the index each document must be written to by an unversioned bulk overwrite.

        An ILM collection must replace an existing document in the backing index that holds it, or the alias ends up
        with two copies (ADR-0013). New documents are written through the alias, which routes to the write index.

        Args:
            key_list: IDs of the documents about to be overwritten.

        Returns:
            Target index by document ID. Empty for a collection without ILM, so the bulk plan's default applies.

        Raises:
            DataStoreException: If Elasticsearch reports a partial response, timeout, or document error.
        """
        if not self.ilm_config:
            return {}

        found_docs = self._ilm_mget(list(dict.fromkeys(key_list)), source=False)
        return {key: found_docs[key]["_index"] if key in found_docs else self.name for key in key_list}

    @tracer.start_as_current_span(f"{__name__}.commit")
    def commit(self):
        """This function should be overloaded to perform a commit of the index data of all the different hosts
        specified in self.datastore.hosts.

        :return: Should return True of the commit was successful on all hosts
        """
        self.with_retries(self.datastore.client.indices.refresh, index=self.index_name)
        self.with_retries(self.datastore.client.indices.clear_cache, index=self.index_name)
        return True

    @tracer.start_as_current_span(f"{__name__}.refresh_all")
    def refresh_all(self):
        """Refresh every physical index behind the collection alias, including historical ILM indexes.

        Unlike ``commit``, which only refreshes the active index, this makes writes to any index searchable.
        """
        self.with_retries(self.datastore.client.indices.refresh, index=self.name)
        return True

    def fix_replicas(self):
        """This function should be overloaded to fix the replica configuration of the index of all the different hosts
        specified in self.datastore.hosts.

        :return: Should return True of the fix was successful on all hosts
        """
        replicas = self._get_index_settings()["index"]["number_of_replicas"]
        settings = {"number_of_replicas": replicas}
        return self.with_retries(self.datastore.client.indices.put_settings, index=self.index_name, settings=settings)[
            "acknowledged"
        ]

    def fix_shards(self):
        """This function should be overloaded to fix the shard configuration of the index of all the different hosts
        specified in self.datastore.hosts.

        :return: Should return True of the fix was successful on all hosts
        """
        settings = self._get_index_settings()
        clone_settings = {"index.number_of_replicas": 0}
        clone_finish_settings = None
        clone_setup_settings = None
        method = None
        target_node = ""
        temp_name = f"{self.name}__fix_shards"

        indexes_settings = self.with_retries(self.datastore.client.indices.get_settings)
        current_settings = indexes_settings.get(self._get_current_alias(self.name), None)
        if not current_settings:
            raise DataStoreException(
                "Could not get current index settings. Something is wrong and requires manual intervention..."
            )

        cur_replicas = int(current_settings["settings"]["index"]["number_of_replicas"])
        cur_shards = int(current_settings["settings"]["index"]["number_of_shards"])
        target_shards = int(settings["index"]["number_of_shards"])
        clone_finish_settings = {
            "index.number_of_replicas": cur_replicas,
            "index.routing.allocation.require._name": None,
        }

        if cur_shards > target_shards:
            logger.info(
                "Current shards (%s) is bigger then target shards (%s), we will be shrinking the index.",
                cur_shards,
                target_shards,
            )
            if cur_shards % target_shards != 0:
                logger.info("The target shards is not a factor of the current shards, aborting...")
                return
            else:
                # With format="json" the client returns a list of nodes, but it is typed as an object or text response.
                target_node = self.with_retries(self.datastore.client.cat.nodes, format="json")[0]["name"]  # type: ignore
                clone_setup_settings = {
                    "index.number_of_replicas": 0,
                    "index.routing.allocation.require._name": target_node,
                }
                method = self.datastore.client.indices.shrink
        elif cur_shards < target_shards:
            logger.info(
                "Current shards (%s) is smaller then target shards (%s), we will be splitting the index.",
                cur_shards,
                target_shards,
            )
            if target_shards % cur_shards != 0:
                logger.warning("The current shards is not a factor of the target shards, aborting...")
                return
            else:
                method = self.datastore.client.indices.split
        else:
            logger.info(
                "Current shards (%s) is equal to the target shards (%s), only housekeeping operations will be "
                "performed.",
                cur_shards,
                target_shards,
            )

        if method:
            # Before we do anything, we should make sure the source index is in a good state
            logger.info("Waiting for %s status to be GREEN.", self.name.upper())
            self._wait_for_status(self.name, min_status="green")

            # Block all indexes to be written to
            logger.info("Set a datastore wide write block on Elastic.")
            self.with_retries(self.datastore.client.indices.put_settings, settings=write_block_settings)

            # Clone it onto a temporary index
            if not self.with_retries(self.datastore.client.indices.exists, index=temp_name):
                # if there are specific settings to be applied to the index, apply them
                if clone_setup_settings:
                    logger.info("Relocating index to node %s.", target_node.upper())
                    self.with_retries(
                        self.datastore.client.indices.put_settings,
                        index=self.index_name,
                        settings=clone_setup_settings,
                    )

                    # Make sure no shard are relocating
                    while self.datastore.client.cluster.health(index=self.index_name)["relocating_shards"] != 0:
                        time.sleep(1)

                # Make a clone of the current index
                logger.info("Cloning %s into %s.", self.index_name.upper(), temp_name.upper())
                self._safe_index_copy(
                    self.datastore.client.indices.clone,
                    self.index_name,
                    temp_name,
                    settings=clone_settings,
                    min_status="green",
                )

            # Make 100% sure temporary index is ready
            logger.info("Waiting for %s status to be GREEN.", temp_name.upper())
            self._wait_for_status(temp_name, "green")

            # Make sure temporary index is the alias if not already
            if self._get_current_alias(self.name) != temp_name:
                logger.info(
                    "Make %s the current alias for %s and delete %s.",
                    temp_name.upper(),
                    self.name.upper(),
                    self.index_name.upper(),
                )
                # Make the hot index the temporary index while deleting the original index
                alias_actions = [
                    {"add": {"index": temp_name, "alias": self.name}},
                    {"remove_index": {"index": self.index_name}},
                ]
                self.with_retries(self.datastore.client.indices.update_aliases, actions=alias_actions)

            # Make sure the original index is deleted
            if self.with_retries(self.datastore.client.indices.exists, index=self.index_name):
                logger.info("Delete extra %s index.", self.index_name.upper())
                self.with_retries(self.datastore.client.indices.delete, index=self.index_name)

            # Shrink/split the temporary index into the original index
            logger.info("Perform shard fix operation from %s to %s.", temp_name.upper(), self.index_name.upper())
            self._safe_index_copy(method, temp_name, self.index_name, settings=settings)

            # Make the original index the new alias
            logger.info(
                "Make %s the current alias for %s and delete %s.",
                self.index_name.upper(),
                self.name.upper(),
                temp_name.upper(),
            )
            alias_actions = [
                {"add": {"index": self.index_name, "alias": self.name}},
                {"remove_index": {"index": temp_name}},
            ]
            self.with_retries(self.datastore.client.indices.update_aliases, actions=alias_actions)

        # Restore writes
        logger.debug("Restore datastore wide write operation on Elastic.")
        self.with_retries(self.datastore.client.indices.put_settings, settings=write_unblock_settings)

        # Restore normal routing and replicas
        logger.debug("Restore original routing table for %s.", self.name.upper())
        self.with_retries(
            self.datastore.client.indices.put_settings,
            index=self.name,
            settings=clone_finish_settings,
        )

    def _index_doc_count(self: Self, index: str) -> int:
        """Return the number of documents in a physical index.

        :param index: the name of the physical index to count documents in
        :return: the number of documents currently stored in the index
        """
        self.with_retries(self.datastore.client.indices.refresh, index=index)
        return self.with_retries(self.datastore.client.count, index=index)["count"]

    def reindex(self: Self, allow_failures: bool = False, request_timeout: int = 60):
        """Reindex all the data of the collection into a freshly mapped index.

        For every physical index in ``self.index_list_full`` the data is copied into a temporary
        ``__reindex`` index that uses the current mappings/settings. Writes to the source
        index are blocked while the copy runs so the reindex result and document counts can
        be validated before the original index is deleted. The temporary index is only
        collapsed back onto the original name once those checks pass.

        :param allow_failures: when ``True``, proceed even if the reindex reported document
            failures or version conflicts, or if the document counts do not match. This is
            DESTRUCTIVE: documents that could not be converted to the new mappings will be
            permanently dropped. Only use this for intentional lossy migrations.
        :param request_timeout: transport timeout in seconds for synchronous index-copy
            operations. Defaults to 60 seconds.
        :return: ``True`` when the reindex (and validation) completed successfully on all
            indexes.
        :raises DataStoreException: if a reindex reported failures/conflicts, or if the
            document count of the reindexed data does not match the source, and
            ``allow_failures`` is ``False``. The ``__reindex`` index is left in place so the
            operation can be recovered with :meth:`reindex_cleanup`.
        """
        logger.warning("Beginning Reindex")
        self._refresh_ilm_index_name()
        for index in self.index_list_full:
            new_name = f"{index}__reindex"
            index_data = None
            source_count = None
            source_writes_blocked = False

            source_exists = self.with_retries(self.datastore.client.indices.exists, index=index)
            target_exists = self.with_retries(self.datastore.client.indices.exists, index=new_name)

            # Never reindex while a '__reindex' index already exists. Its presence means a previous
            # reindex was interrupted, and the leftover may be stale or incomplete. Committing it
            # could silently replace live data, so force the operator to reconcile the state with
            # --cleanup before any new reindex is attempted.
            if target_exists:
                raise DataStoreException(
                    f"A leftover reindex index '{new_name}' already exists. This usually means a previous "
                    f"reindex was interrupted. Refusing to reindex because '{new_name}' may contain stale "
                    f"or incomplete data. Run the reindex script with --cleanup to reconcile the state "
                    f"if '{index}' still exists, or manually recover '{new_name}' if the source index is "
                    f"missing, then retry the reindex."
                )

            if not source_exists:
                logger.warning("Neither %s nor %s exist, nothing to reindex.", index, new_name)
                continue

            try:
                # Get information about the index to reindex
                index_data = self.with_retries(self.datastore.client.indices.get, index=index)[index]

                logger.warning("Block writes to source index %s", index)
                self.with_retries(
                    self.datastore.client.indices.put_settings,
                    index=index,
                    settings=write_block_settings,
                )
                source_writes_blocked = True

                # Record the number of documents we expect to migrate after writes are blocked.
                source_count = self._index_doc_count(index)
                logger.warning("Source index %s contains %s document(s)", index, source_count)

                # Create reindex target
                logger.warning("Creating new index with name %s", new_name)
                self.with_retries(
                    self.datastore.client.indices.create,
                    index=new_name,
                    mappings=self._get_index_mappings(),
                    settings=self._get_reindex_settings(index_data),
                )

                # Reindex data into target
                logger.warning("Beginning reindex from %s to %s", index, new_name)
                r_task = self.with_retries(
                    self.datastore.client.reindex,
                    source={"index": index},
                    dest={"index": new_name},
                    wait_for_completion=False,
                )
                logger.warning("Reindex taskId: %s", r_task["task"])
                reindex_result = self._get_task_results(r_task, strict=False)

                # Validate the reindex did not silently drop or conflict on documents before
                # we commit to deleting the source index further down.
                self._validate_reindex_result(index, new_name, reindex_result, allow_failures)

                logger.warning("Committing reindexed data in index %s", new_name)
                self.with_retries(self.datastore.client.indices.refresh, index=new_name)
                self.with_retries(self.datastore.client.indices.clear_cache, index=new_name)

                # Compare the document counts of the source and reindexed indexes before deleting
                # the source so a silent document drop is caught.
                target_count = self._index_doc_count(new_name)
                self._validate_reindex_counts(index, new_name, source_count, target_count, allow_failures)

                logger.warning("Deleting old index %s", index)
                self.with_retries(self.datastore.client.indices.delete, index=index)
                source_writes_blocked = False

                logger.warning("Block writes to reindex target %s", new_name)
                self.with_retries(
                    self.datastore.client.indices.put_settings,
                    index=new_name,
                    settings=write_block_settings,
                )

                logger.warning("Renaming reindexed index from %s to %s", new_name, index)
                try:
                    self._safe_index_copy(
                        self.datastore.client.indices.clone,
                        new_name,
                        index,
                        settings=self._get_index_settings(),
                        request_timeout=request_timeout,
                    )

                    alias_actions = []
                    aliases = index_data.get("aliases", {})
                    for alias, alias_data in aliases.items():
                        alias_action = {"index": index, "alias": alias}
                        alias_action.update(alias_data)
                        alias_actions.append({"add": alias_action})
                    alias_actions.append({"remove_index": {"index": new_name}})
                    self.with_retries(self.datastore.client.indices.update_aliases, actions=alias_actions)

                    if bool(self.with_retries(self.datastore.client.indices.exists, index=new_name)):
                        logger.warning("Deleting reindex target %s", new_name)
                        self.with_retries(self.datastore.client.indices.delete, index=new_name)
                finally:
                    if bool(self.with_retries(self.datastore.client.indices.exists, index=index)):
                        logger.warning("Unblock writes to the index")
                        self.with_retries(
                            self.datastore.client.indices.put_settings,
                            index=index,
                            settings=write_unblock_settings,
                        )
            except Exception:
                if source_writes_blocked and bool(self.with_retries(self.datastore.client.indices.exists, index=index)):
                    logger.warning("Unblock writes to source index %s after failed reindex", index)
                    self.with_retries(
                        self.datastore.client.indices.put_settings,
                        index=index,
                        settings=write_unblock_settings,
                    )
                raise

        return True

    def _get_reindex_settings(self: Self, index_data: dict) -> dict:
        """Build settings for a reindex target without dropping ILM lifecycle metadata."""
        settings = self._get_index_settings()
        lifecycle = index_data.get("settings", {}).get("index", {}).get("lifecycle")
        if lifecycle:
            settings["index"]["lifecycle"] = deepcopy(lifecycle)
        return settings

    def _validate_reindex_result(self: Self, index, new_name, reindex_result, allow_failures):
        """Validate the result of an Elasticsearch reindex task.

        :param index: the source index being reindexed
        :param new_name: the temporary ``__reindex`` index being written to
        :param reindex_result: the ``response``/``status`` payload returned by the reindex task
        :param allow_failures: when ``True``, log the problems but do not abort
        :raises DataStoreException: if the reindex reported failures or version conflicts and
            ``allow_failures`` is ``False``
        """
        failures = reindex_result.get("failures", []) if reindex_result else []
        version_conflicts = reindex_result.get("version_conflicts", 0) if reindex_result else 0

        if not failures and not version_conflicts:
            return

        # Summarize the failures so the operator understands what went wrong
        summary = (
            f"Reindex of {index} into {new_name} reported {len(failures)} document failure(s) "
            f"and {version_conflicts} version conflict(s)."
        )
        for failure in failures[:10]:
            cause = failure.get("cause", failure)
            logger.error(
                "Reindex failure on document %s: %s - %s",
                failure.get("id", "<unknown>"),
                cause.get("type", "<unknown>"),
                cause.get("reason", cause),
            )
        if len(failures) > 10:
            logger.error("... and %s additional failure(s) not shown.", len(failures) - 10)

        if allow_failures:
            logger.warning("%s Proceeding anyway because allow_failures is set (DESTRUCTIVE).", summary)
            return

        raise DataStoreException(
            f"{summary} Aborting before deleting the source index to prevent data loss. The '{new_name}' "
            f"index has been left in place; run the reindex script with --cleanup to remove it and restore "
            f"'{index}', then retry. Re-run with --allow-failures only if you intend to drop the "
            f"un-convertible documents."
        )

    def _validate_reindex_counts(self: Self, index, new_name, source_count, target_count, allow_failures):
        """Validate that the reindexed index contains the same number of documents as the source.

        :param index: the source index being reindexed
        :param new_name: the temporary ``__reindex`` index being written to
        :param source_count: the number of documents in the source index
        :param target_count: the number of documents in the reindexed index
        :param allow_failures: when ``True``, log the mismatch but do not abort
        :raises DataStoreException: if the counts differ and ``allow_failures`` is ``False``
        """
        if source_count == target_count:
            logger.warning("Document count validated: %s document(s) in both %s and %s", source_count, index, new_name)
            return

        summary = (
            f"Document count mismatch reindexing {index} into {new_name}: "
            f"source has {source_count} document(s) but reindex target has {target_count}."
        )

        if allow_failures:
            logger.warning("%s Proceeding anyway because allow_failures is set (DESTRUCTIVE).", summary)
            return

        raise DataStoreException(
            f"{summary} Aborting before deleting the source index to prevent data loss. The '{new_name}' "
            f"index has been left in place; run the reindex script with --cleanup to remove it and restore "
            f"'{index}', then retry. Re-run with --allow-failures only if you intend to accept the count "
            f"mismatch."
        )

    def reindex_cleanup(self):
        """Recover from a failed or interrupted :meth:`reindex` run.

        For every physical index that still has a leftover ``__reindex`` index, restore the source
        index's original aliases and delete the orphaned ``__reindex`` index. If the source
        index is missing, raise an error instead of deleting ``__reindex`` because it may
        be the only remaining copy of the data.

        Write blocks set during reindexing are cleared so the collection is usable again.

        :return: ``True`` when cleanup completed on all indexes
        """
        logger.warning("Beginning reindex cleanup")
        self._refresh_ilm_index_name()
        for index in self.index_list_full:
            new_name = f"{index}__reindex"

            if not self.with_retries(self.datastore.client.indices.exists, index=new_name):
                logger.info("No leftover reindex index found for %s, nothing to clean up.", index)
                continue

            if not self.with_retries(self.datastore.client.indices.exists, index=index):
                raise DataStoreException(
                    f"Source index '{index}' is missing but leftover reindex index '{new_name}' exists. "
                    f"Cannot safely clean up because '{new_name}' may be the only remaining copy of the data. "
                    f"Manually recover '{new_name}' or delete it if the data is no longer needed."
                )

            logger.warning("Restoring aliases for %s and removing leftover index %s", index, new_name)
            index_data = self.with_retries(self.datastore.client.indices.get, index=index)[index]
            new_index_data = self.with_retries(self.datastore.client.indices.get, index=new_name)[new_name]
            source_aliases = index_data.get("aliases", {})
            reindex_aliases = new_index_data.get("aliases", {})

            alias_actions = []
            for alias in sorted(set(source_aliases) | set(reindex_aliases)):
                source_alias_data = source_aliases.get(alias, {})
                reindex_alias_data = reindex_aliases.get(alias, {})

                add_alias_data = {"index": index, "alias": alias}
                add_alias_data.update(source_alias_data)
                if source_alias_data.get("is_write_index", False) or reindex_alias_data.get("is_write_index", False):
                    add_alias_data["is_write_index"] = True

                alias_actions.append({"add": add_alias_data})

            for alias in reindex_aliases:
                alias_actions.append({"remove": {"index": new_name, "alias": alias}})

            if alias_actions:
                logger.warning("Restoring aliases to %s", index)
                self.with_retries(self.datastore.client.indices.update_aliases, actions=alias_actions)

            logger.warning("Deleting leftover reindex index %s", new_name)
            self.with_retries(self.datastore.client.indices.delete, index=new_name)

            logger.warning("Unblock write to the index")
            self.with_retries(
                self.datastore.client.indices.put_settings,
                index=index,
                settings=write_unblock_settings,
            )

        return True

    @overload
    def multiget(
        self: Self,
        key_list: Sequence[str],
        as_dictionary: Literal[True] = True,
        as_obj: Literal[True] = True,
        error_on_missing: bool = True,
        version: Literal[False] = False,
    ) -> dict[str, ModelType]: ...  # codeql[py/ineffectual-statement]

    @overload
    def multiget(
        self: Self,
        key_list: Sequence[str],
        as_dictionary: Literal[True] = True,
        *,
        as_obj: Literal[False],
        error_on_missing: bool = True,
        version: Literal[False] = False,
    ) -> dict[str, dict[str, Any]]: ...  # codeql[py/ineffectual-statement]

    @overload
    def multiget(
        self: Self,
        key_list: Sequence[str],
        as_dictionary: Literal[True],
        as_obj: Literal[False],
        error_on_missing: bool = True,
        version: Literal[False] = False,
    ) -> dict[str, dict[str, Any]]: ...  # codeql[py/ineffectual-statement]

    @overload
    def multiget(
        self: Self,
        key_list: Sequence[str],
        as_dictionary: Literal[False],
        as_obj: Literal[True] = True,
        error_on_missing: bool = True,
        version: Literal[False] = False,
    ) -> list[ModelType]: ...  # codeql[py/ineffectual-statement]

    @overload
    def multiget(
        self: Self,
        key_list: Sequence[str],
        as_dictionary: Literal[False],
        as_obj: Literal[False],
        error_on_missing: bool = True,
        version: Literal[False] = False,
    ) -> list[dict[str, Any]]: ...  # codeql[py/ineffectual-statement]

    @overload
    def multiget(
        self: Self,
        key_list: Sequence[str],
        as_dictionary: Literal[True] = True,
        as_obj: Literal[True] = True,
        error_on_missing: bool = True,
        *,
        version: Literal[True],
    ) -> dict[str, tuple[ModelType, str]]: ...  # codeql[py/ineffectual-statement]

    @overload
    def multiget(
        self: Self,
        key_list: Sequence[str],
        as_dictionary: Literal[True],
        as_obj: Literal[True],
        error_on_missing: bool,
        version: Literal[True],
    ) -> dict[str, tuple[ModelType, str]]: ...  # codeql[py/ineffectual-statement]

    @overload
    def multiget(
        self: Self,
        key_list: Sequence[str],
        as_dictionary: Literal[True] = True,
        *,
        as_obj: Literal[False],
        error_on_missing: bool = True,
        version: Literal[True],
    ) -> dict[str, tuple[dict[str, Any], str]]: ...  # codeql[py/ineffectual-statement]

    @overload
    def multiget(
        self: Self,
        key_list: Sequence[str],
        as_dictionary: Literal[True],
        as_obj: Literal[False],
        error_on_missing: bool = True,
        *,
        version: Literal[True],
    ) -> dict[str, tuple[dict[str, Any], str]]: ...  # codeql[py/ineffectual-statement]

    @overload
    def multiget(
        self: Self,
        key_list: Sequence[str],
        as_dictionary: Literal[True],
        as_obj: Literal[False],
        error_on_missing: bool,
        version: Literal[True],
    ) -> dict[str, tuple[dict[str, Any], str]]: ...  # codeql[py/ineffectual-statement]

    @overload
    def multiget(
        self: Self,
        key_list: Sequence[str],
        as_dictionary: Literal[False],
        as_obj: Literal[True] = True,
        error_on_missing: bool = True,
        *,
        version: Literal[True],
    ) -> list[tuple[ModelType, str]]: ...  # codeql[py/ineffectual-statement]

    @overload
    def multiget(
        self: Self,
        key_list: Sequence[str],
        as_dictionary: Literal[False],
        as_obj: Literal[True],
        error_on_missing: bool,
        version: Literal[True],
    ) -> list[tuple[ModelType, str]]: ...  # codeql[py/ineffectual-statement]

    @overload
    def multiget(
        self: Self,
        key_list: Sequence[str],
        as_dictionary: Literal[False],
        as_obj: Literal[False],
        error_on_missing: bool = True,
        *,
        version: Literal[True],
    ) -> list[tuple[dict[str, Any], str]]: ...  # codeql[py/ineffectual-statement]

    @overload
    def multiget(
        self: Self,
        key_list: Sequence[str],
        as_dictionary: Literal[False],
        as_obj: Literal[False],
        error_on_missing: bool,
        version: Literal[True],
    ) -> list[tuple[dict[str, Any], str]]: ...  # codeql[py/ineffectual-statement]

    def multiget(
        self: Self,
        key_list: Sequence[str],
        as_dictionary: bool = True,
        as_obj: bool = True,
        error_on_missing: bool = True,
        version: bool = False,
    ) -> dict[str, Any] | list[Any]:
        """Get a list of documents from the datastore, normalized using the model class.

        Duplicate keys in ``key_list`` are deduplicated (preserving first-seen order) and are
        not preserved in the output, even when ``as_dictionary=False``.

        Both ILM and non-ILM collections execute real-time multi-gets and raise
        :class:`DataStoreException` when Elasticsearch reports a timeout, failed shards, or a
        per-document error.

        Args:
            key_list: Sequence of document keys to get. Duplicate keys are deduplicated.
            as_dictionary: Return a dictionary keyed by document ID or a list.
            as_obj: Return normalized model objects or raw dicts.
            error_on_missing: Raise :class:`MultiKeyError` when any requested key is missing.
            version: Return ``(document, version_token)`` tuples matching ``get(version=True)``
                for optimistic-concurrency saves.

        Returns:
            Dictionary or list of documents, or ``(document, version_token)`` tuples when
            ``version=True``.

        Raises:
            MultiKeyError: If ``error_on_missing`` is True and any requested key is missing.
            DataStoreException: If Elasticsearch reports a partial response, timeout, or document error.
        """
        keys = list(dict.fromkeys(key_list))

        def add_to_output(row: dict[str, Any]) -> None:
            data_id = row["_id"]
            data_output: dict[str, Any] = dict(row["_source"])
            if "__non_doc_raw__" in data_output:
                value: Any = data_output["__non_doc_raw__"]
            else:
                data_output.pop("id", None)
                value = self.normalize(
                    data_output, as_obj=as_obj, metadata=_response_metadata(row, doc_id=data_id), read=True
                )

            if version:
                value = (value, self._version_token(row))

            if isinstance(out, dict):
                out[data_id] = value
            else:
                out.append(value)

        out: dict[str, Any] | list[Any] = {} if as_dictionary else []
        missing_keys: list[str] = []

        if keys and self.ilm_config:
            found_docs = self._ilm_mget(keys)
            for key in keys:
                row = found_docs.get(key)
                if row is None:
                    missing_keys.append(key)
                else:
                    add_to_output(row)
        elif keys:
            response = response_body(
                self.with_retries(self.datastore.client.mget, ids=keys, index=self.name, realtime=True)
            )
            self._ensure_mget_complete(response)

            found_rows: dict[str, dict[str, Any]] = {}
            for row in response.get("docs", []):
                if "error" in row:
                    raise DataStoreException(
                        f"Multi-get failed for index {row.get('_index')} document {row.get('_id')}: {row['error']!r}"
                    )
                if not row.get("found"):
                    continue

                doc_id = row["_id"]
                if doc_id in found_rows:
                    logger.error("MGet returned multiple documents for id: %s", doc_id)
                    continue
                found_rows[doc_id] = row

            for key in keys:
                row = found_rows.get(key)
                if row is None:
                    missing_keys.append(key)
                else:
                    add_to_output(row)

        if missing_keys and error_on_missing:
            raise MultiKeyError(missing_keys, out)

        return out

    @staticmethod
    def _build_query(
        query: str | dsl.query.Query | None,
        *,
        filters: list[str] | str | None = None,
        access_control: str | None = None,
        default_field: str | None = None,
    ) -> dsl.query.Query:
        """Build a DSL query with optional ``query_string`` filters and access control."""
        if isinstance(query, dsl.query.Query):
            base_query = query
        else:
            query_params = {"default_field": default_field} if default_field else {}
            base_query = dsl.Q("query_string", query=query, **query_params)

        if isinstance(filters, str):
            parsed_filters = [filters]
        elif filters:
            parsed_filters = list(filters)
        else:
            parsed_filters = []

        if access_control:
            parsed_filters.append(access_control)

        if not parsed_filters:
            return base_query

        return dsl.Q(
            "bool",
            must=[base_query],
            filter=[dsl.Q("query_string", query=filter_query) for filter_query in parsed_filters],
        )

    def _locate_ilm_documents(self: Self, keys: list[str]) -> dict[str, list[str]]:
        """Map document IDs to the backing indexes that contain them, newest first, using a real-time multi-get."""
        locations: dict[str, list[str]] = {}
        for batch in chunk(list(dict.fromkeys(keys)), self.MAX_SEARCH_ROWS):
            self._ilm_mget(list(batch), source=False, locations=locations)

        for indexes in locations.values():
            indexes.sort(reverse=True)
        return locations

    @overload
    def normalize(
        self: Self,
        data: Any,
        *,
        partial: bool = False,
        metadata: dict[str, Any] | None = None,
        read: bool = False,
    ) -> ModelType | None: ...

    @overload
    def normalize(
        self: Self,
        data: Any,
        as_obj: Literal[True],
        *,
        partial: bool = False,
        metadata: dict[str, Any] | None = None,
        read: bool = False,
    ) -> ModelType | None: ...

    @overload
    def normalize(
        self: Self,
        data: Any,
        as_obj: Literal[False],
        *,
        partial: bool = False,
        metadata: dict[str, Any] | None = None,
        read: bool = False,
    ) -> dict[str, Any] | None: ...

    def normalize(
        self: Self,
        data: Any,
        as_obj: bool = True,
        *,
        partial: bool = False,
        metadata: dict[str, Any] | None = None,
        read: bool = False,
    ) -> Any:
        """Normalize the data using the model class

        :param as_obj: Return an object instead of a dictionary
        :param data: data to normalize
        :param partial: Validate only the supplied fields, for projections and partial documents
        :param metadata: Elasticsearch metadata to set on the model's meta, overriding any it already has
        :param read: Ignore unknown fields, so documents written by older versions still load
        :return: instance of the model class
        """
        if data is None or self.model_class is None:
            return data

        metadata = metadata or {}
        if isinstance(data, self.model_class):
            if not as_obj:
                return data.as_primitives()
            metadata = {**data.meta.model_dump(exclude_none=True), **metadata}
            if partial:
                for name, value in metadata.items():
                    setattr(data.meta, name, value)
                return data
            data = data.model_dump(by_alias=True)
        elif isinstance(data, BaseModel):
            data = data.model_dump(by_alias=True)
        elif isinstance(data, dict):
            data = deepcopy(cast("dict[str, Any]", data))
        else:
            return data

        data = {key: value for key, value in data.items() if key not in MODEL_BANNED_FIELDS and key != "id"}
        if not as_obj:
            return data

        data.pop("__index", None)
        if partial:
            return construct_partial(self.model_class, data, meta=metadata, ignore_unknown=read)
        return self.model_class.model_validate({"meta": metadata, **data}, extra="ignore" if read else None)

    def _search_exists(self: Self, key: str, access_control: str | None = None, version: str | None = None) -> bool:
        """Check document existence with an alias-safe search query.

        When ``version`` is given, only the searchable revision with that version token counts, so a filter is never
        evaluated against an older or newer revision than the one the caller holds.
        """
        query = self._build_query(dsl.Q("ids", values=[key]), access_control=access_control).to_dict()

        if version is not None:
            result = response_body(
                self.with_retries(
                    self.datastore.client.search,
                    index=self.name,
                    query=query,
                    size=1,
                    source=False,
                    seq_no_primary_term=True,
                )
            )
            return any(self._version_token(hit) == version for hit in result["hits"]["hits"])

        result = response_body(
            self.with_retries(
                self.datastore.client.search,
                index=self.name,
                query=query,
                size=0,
                track_total_hits=True,
            )
        )
        return total_hits_value(result["hits"]["total"]) > 0

    def exists(self: Self, key: str, access_control: str | None = None, version: str | None = None) -> bool:
        """Check if a document exists in the datastore.

        When both ``access_control`` and ``version`` are given, the requested revision is checked for
        searchability first. If it is not yet searchable, the collection is refreshed before the filter is applied,
        so a just-written revision is not denied only because it has not been indexed yet. A different revision is
        still denied.

        :param key: key of the document to get from the datastore
        :param access_control: optional access control filter to limit the existence check
        :param version: optional version token; with ``access_control``, only that searchable revision counts
        :return: true/false depending if the document exists or not
        """
        if access_control and version is not None:
            if not self._search_exists(key, version=version):
                self.refresh_all()
            return self._search_exists(key, access_control=access_control, version=version)

        if access_control:
            return self._search_exists(key, access_control=access_control)

        if self.ilm_config:
            return key in self._ilm_mget([key], source=False)

        try:
            return cast(bool, self.with_retries(self.datastore.client.exists, index=self.name, id=key, _source=False))
        except elasticsearch.BadRequestError:
            logger.exception(
                "Single-document existence check failed on %s; falling back to an alias-safe search.",
                self.name,
            )
            return self._search_exists(key, access_control=access_control)

    @staticmethod
    def _ensure_mget_complete(response: Any) -> None:
        """Raise when Elasticsearch reports a timed-out or partially failed multi-get response."""
        if response.get("timed_out") or response.get("_shards", {}).get("failed"):
            raise DataStoreException("Incomplete Elasticsearch multi-get response.")

    def existing_ids(self: Self, key_list: Sequence[str]) -> set[str]:
        """Return the subset of document IDs that currently exist using source-free real-time multi-get.

        Args:
            key_list: Document IDs to verify.

        Returns:
            Set of document IDs confirmed to exist in the collection.

        Raises:
            DataStoreException: If Elasticsearch reports a partial response, timeout, or document error.
        """
        unique_keys = list(dict.fromkeys(key_list))
        if not unique_keys:
            return set()

        if self.ilm_config:
            return set(self._ilm_mget(unique_keys, source=False))

        response = self.with_retries(
            self.datastore.client.mget,
            index=self.name,
            ids=unique_keys,
            realtime=True,
            source=False,
        )
        self._ensure_mget_complete(response)

        found_ids: set[str] = set()
        for row in response.get("docs", []):
            if "error" in row:
                raise DataStoreException(
                    f"Multi-get failed for index {row.get('_index')} document {row.get('_id')}: {row['error']!r}"
                )
            if row.get("found"):
                found_ids.add(row["_id"])
        return found_ids

    def _order_alias_indices(self: Self, alias_response: ABCMapping[str, Any]) -> list[str]:
        """Return concrete alias backing indexes ordered newest-first."""

        def sort_key(item: tuple[str, Any]) -> tuple[bool, str]:
            index_name, raw_node = item
            node: Any = raw_node
            for key in ("aliases", self.name):
                node = cast(ABCMapping[str, Any], node).get(key) if isinstance(node, ABCMapping) else None
            is_write = (
                bool(cast(ABCMapping[str, Any], node).get("is_write_index", False))
                if isinstance(node, ABCMapping)
                else False
            )
            return (is_write, index_name)

        return [index_name for index_name, _ in sorted(alias_response.items(), key=sort_key, reverse=True)]

    def _refresh_ilm_alias_indices(self: Self, force: bool = False) -> list[str]:
        """Refresh the cached concrete backing index list for this collection's alias."""
        now = time.monotonic()
        if (
            not force
            and self._ilm_alias_refreshed_at is not None
            and (now - self._ilm_alias_refreshed_at) < self.ILM_ALIAS_REFRESH_INTERVAL
        ):
            return self._ilm_alias_indices

        try:
            alias_response = self.with_retries(self.datastore.client.indices.get_alias, name=self.name)
        except elasticsearch.exceptions.NotFoundError:
            self._ilm_alias_indices = []
        else:
            raw_body: Any = (
                alias_response if isinstance(alias_response, ABCMapping) else getattr(alias_response, "body", None)
            )
            if not isinstance(raw_body, ABCMapping):
                raise DataStoreException("Elasticsearch alias lookup returned a malformed response.")
            self._ilm_alias_indices = self._order_alias_indices(cast(ABCMapping[str, Any], raw_body))

        self._ilm_alias_refreshed_at = now
        return self._ilm_alias_indices

    @staticmethod
    def _is_index_not_found_error(error: Any) -> bool:
        """Return whether a per-document multi-get error is an index_not_found_exception."""
        if not isinstance(error, ABCMapping):
            return "index_not_found_exception" in str(error)
        error_map = cast(ABCMapping[str, Any], error)
        if error_map.get("type") == "index_not_found_exception":
            return True
        root_cause = error_map.get("root_cause")
        return isinstance(root_cause, list) and any(
            isinstance(cause, ABCMapping)
            and cast(ABCMapping[str, Any], cause).get("type") == "index_not_found_exception"
            for cause in cast(list[Any], root_cause)
        )

    def _execute_ilm_mget(
        self: Self,
        indices: list[str],
        key_list: list[str],
        source: bool | None = None,
        locations: dict[str, list[str]] | None = None,
    ) -> tuple[dict[str, dict[str, Any]], list[tuple[str | None, str | None, Any]]]:
        """Run one multi-get across concrete indexes assuming unique IDs across the alias (ADR-0013)."""
        docs = [{"_index": index, "_id": key} for index in indices for key in key_list]
        kwargs: dict[str, Any] = {"docs": docs, "realtime": True}
        if source is not None:
            kwargs["source"] = source

        response = response_body(self.with_retries(self.datastore.client.mget, **kwargs))
        self._ensure_mget_complete(response)
        found_docs: dict[str, dict[str, Any]] = {}
        missing_index_errors: list[tuple[str | None, str | None, Any]] = []
        for row in response.get("docs", []):
            if "error" in row:
                error = row["error"]
                if not self._is_index_not_found_error(error):
                    raise DataStoreException(
                        f"Multi-get failed for index {row.get('_index')} document {row.get('_id')}: {error!r}"
                    )
                missing_index_errors.append((row.get("_index"), row.get("_id"), error))
                continue

            if not row.get("found"):
                continue

            # Indexes are ordered newest first, so keep the first copy and record every location.
            found_docs.setdefault(row["_id"], row)
            if locations is not None:
                locations.setdefault(row["_id"], []).append(row["_index"])

        return found_docs, missing_index_errors

    def _ilm_mget(
        self: Self,
        key_list: list[str],
        source: bool | None = None,
        locations: dict[str, list[str]] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Execute a real-time multi-get across an ILM collection's concrete backing indexes."""
        if not key_list:
            return {}

        indices = self._ilm_alias_indices or self._refresh_ilm_alias_indices()
        if not indices:
            return {}

        found_docs, missing_index_errors = self._execute_ilm_mget(indices, key_list, source=source, locations=locations)
        missing_ids = [key for key in key_list if key not in found_docs]
        if not missing_ids and not missing_index_errors:
            return found_docs

        # Bypass the miss throttle when Elasticsearch reports a missing backing index.
        refreshed_indices = self._refresh_ilm_alias_indices(force=bool(missing_index_errors))
        new_indices = [index for index in refreshed_indices if index not in indices]
        if missing_ids and new_indices:
            retry_found, retry_errors = self._execute_ilm_mget(
                new_indices, missing_ids, source=source, locations=locations
            )
            found_docs.update(retry_found)
            missing_index_errors.extend(retry_errors)

        for error_index, error_doc_id, error in missing_index_errors:
            if error_index is None or error_index in refreshed_indices:
                raise DataStoreException(f"Multi-get failed for index {error_index} document {error_doc_id}: {error!r}")

        return found_docs

    def _get(self: Self, key: Any, retries: int | None) -> tuple[dict[str, Any] | None, str]:
        """Fetch a raw Elasticsearch document along with its version token.

        Versioned get-save for atomic update has two paths:
            1. Document doesn't exist at all. Create token will be returned for version.
               This way only the first query to try and create the document will succeed.
            2. Document exists. A version string with the info needed to do a versioned save is returned.

        The create token is needed to differentiate between "I'm saving a new
        document non-atomic (version=None)" and "I'm saving a new document
        atomically (version=CREATE_TOKEN)".
        """
        if retries is None:
            retries = self.RETRY_NONE

        done = False
        while not done:
            try:
                doc: dict[str, Any] | None
                if self.ilm_config:
                    doc = self._ilm_mget([key]).get(key)
                else:
                    doc = response_body(self.with_retries(self.datastore.client.get, index=self.name, id=key))
            except elasticsearch.exceptions.NotFoundError:
                doc = None

            if doc is not None:
                return doc, self._version_token(doc)

            if retries < 0:
                time.sleep(0.05)
            else:
                done = True

        return None, CREATE_TOKEN

    def _get_normalized(self: Self, key: Any, retries: int, as_obj: bool, version: bool) -> Any:
        doc, version_token = self._get(key, retries)
        if doc is None:
            data = None
        elif "__non_doc_raw__" in doc["_source"]:
            data = doc["_source"]["__non_doc_raw__"]
        else:
            source = {name: value for name, value in doc["_source"].items() if name != "id"}
            data = self.normalize(source, as_obj=as_obj, metadata=_response_metadata(doc, doc_id=key), read=True)
        return (data, version_token) if version else data

    def _version_token(self, document: ABCMapping[str, Any]) -> str:
        """Build a version token from an Elasticsearch read or write response."""
        version = f"{document['_seq_no']}---{document['_primary_term']}"
        return f"{document['_index']}---{version}" if self.ilm_config else version

    def get_version_write_target(self: Self, version: str) -> tuple[str, str, str]:
        """Return the concrete write target and optimistic-concurrency values from a version token."""
        version_parts = version.split("---")
        if len(version_parts) == 3:
            index, seq_no, primary_term = version_parts
            return index, seq_no, primary_term

        if len(version_parts) == 2:
            seq_no, primary_term = version_parts
            return self.name, seq_no, primary_term

        raise DataStoreException(f"Invalid version token for {self.name}: {version!r}")

    @overload
    def get(
        self: Self, key: Any, as_obj: Literal[True], version: Literal[True]
    ) -> tuple[ModelType | None, str]: ...  # codeql[py/ineffectual-statement]

    @overload
    def get(
        self: Self, key: Any, as_obj: Literal[True], version: Literal[False]
    ) -> ModelType | None: ...  # codeql[py/ineffectual-statement]

    @overload
    def get(self: Self, key: Any, as_obj: Literal[True]) -> ModelType | None: ...  # codeql[py/ineffectual-statement]

    @overload
    def get(self: Self, key: Any) -> ModelType | None: ...  # codeql[py/ineffectual-statement]

    @overload
    def get(
        self: Self, key: Any, as_obj: Literal[False], version: Literal[True]
    ) -> tuple[dict[str, Any] | None, str]: ...  # codeql[py/ineffectual-statement]

    @overload
    def get(
        self: Self, key: Any, as_obj: Literal[False], version: Literal[False]
    ) -> dict[str, Any] | None: ...  # codeql[py/ineffectual-statement]

    @overload
    def get(
        self: Self, key: Any, as_obj: Literal[False]
    ) -> dict[str, Any] | None: ...  # codeql[py/ineffectual-statement]

    def get(self: Self, key: Any, as_obj=True, version=False):
        """Get a document from the datastore with a real-time lookup and normalize it with
        the model provided with the collection.

        This is the normal way to get data of the system. A missing document is reported
        without sleeping or retrying; use ``require`` to wait indefinitely for a document to
        appear. ILM collections may still refresh their index list and read again to follow a
        rollover or a removed backing index.

        Args:
            key: ID of the document to get from the datastore.
            as_obj: Whether to return the data as a model object rather than a dict.
            version: Whether to also return the version token of the document.

        Returns:
            The document, or None if it does not exist. When ``version`` is True, a tuple of
            that value and the version token, which is ``CREATE_TOKEN`` for a missing document.
        """
        return self._get_normalized(key, self.RETRY_NONE, as_obj, version)

    def require(self: Self, key, as_obj=True, version=False) -> tuple[dict[str, Any] | ModelType | None, str] | (
        dict[str, Any] | ModelType | None
    ):
        """Get a document from the datastore and retry forever because we know for sure
        that this document should exist. If it does not right now, this will wait for the
        document to show up in the datastore.

        :param archive_access: Temporary sets access value to archive during this call
        :param as_obj: Should the data be returned as an ODM object
        :param key: key of the document to get from the datastore
        :param version: should the version number be returned by the call
        :return: an instance of the model class loaded with the document data
        """
        return self._get_normalized(key, self.RETRY_INFINITY, as_obj, version)

    def save(
        self: Self,
        key: Any,
        data: Any,
        version: str | None = None,
        refresh: Literal["true", "false", "wait_for"] | None = None,
    ) -> str:
        """Save to document to the datastore using the key as its document id.

        The document data will be normalized before being saved in the datastore.

        :param key: ID of the document to save
        :param data: raw data or instance of the model class to save as the document
        :param version: version of the document to save over, if the version check fails this will raise an exception
        :param refresh: 'true' | 'false' | 'wait_for' | None
             Whether to refresh the datastore before returning. 'wait_for' will wait for the change to be visible
             in search.
        :return: The version token of the successful write. Failed writes raise.
        """
        if " " in key:
            raise DataStoreException("You are not allowed to use spaces in datastore keys.")

        data = self.normalize(data)

        if self.model_class and data is not None:
            saved_data = data.as_primitives(hidden_fields=True)
        else:
            if not isinstance(data, dict):
                saved_data = {"__non_doc_raw__": data}
            else:
                saved_data = deepcopy(cast(dict[str, Any], data))

        saved_data["id"] = key
        operation = "index"
        index = self.name
        seq_no = None
        primary_term = None

        if version is None and self.ilm_config:
            _, version = self.get(key, as_obj=False, version=True)

        if version == CREATE_TOKEN:
            operation = "create"
        elif version:
            index, seq_no, primary_term = self.get_version_write_target(version)

        if refresh == "true":
            logger.warning(
                "refresh set to true when saving %s to index %s - this is very costly for performance!", key, self.name
            )

        try:
            response = self.with_retries(
                self.datastore.client.index,
                index=index,
                id=key,
                document=json.dumps(saved_data),
                op_type=operation,
                if_seq_no=seq_no,
                if_primary_term=primary_term,
                raise_conflicts=True,
                refresh=refresh,
            )
        except elasticsearch.BadRequestError as e:
            raise NonRecoverableError(
                f"When saving document {key} to elasticsearch, an exception occurred:\n{repr(e)}\n\n"
                f"Data: {json.dumps(saved_data)}"
            ) from e

        return self._version_token(response_body(response))

    def delete(self: Self, key: str, refresh=None, version=None):
        """This function should delete the underlying document referenced by the key.
        It should return true if the document was in fact properly deleted.

        :param key: id of the document to delete
        :param version: version token returned by ``get(..., version=True)`` for an atomic delete
        :return: True is delete successful
        """
        if version:
            if version == CREATE_TOKEN:
                raise DataStoreException("Cannot delete a document using the create version token.")
            index, seq_no, primary_term = self.get_version_write_target(version)
            try:
                info = response_body(
                    self.with_retries(
                        self.datastore.client.delete,
                        raise_conflicts=True,
                        id=key,
                        index=index,
                        refresh=refresh,
                        if_seq_no=seq_no,
                        if_primary_term=primary_term,
                    )
                )
                return info["result"] == "deleted"
            except elasticsearch.NotFoundError:
                return False

        indexes = self._locate_ilm_documents([key]).get(key, []) if self.ilm_config else [self.name]
        deleted = False
        for index in indexes:
            try:
                info = response_body(
                    self.with_retries(self.datastore.client.delete, id=key, index=index, refresh=refresh)
                )
                deleted = info["result"] == "deleted" or deleted
            except elasticsearch.NotFoundError:
                continue
        return deleted

    def delete_by_query(
        self: Self,
        query: str,
        sort: typing.Any = None,
        max_docs: int | None = None,
        refresh: Literal["true", "false", "wait_for"] | None = None,
        filters: list[str] | None = None,
        access_control: str | None = None,
    ) -> bool:
        """This function should delete the underlying documents referenced by the query.
        It should return true if the documents were in fact properly deleted.

        :param query: Query of the documents to download
        :param filters: Filter queries to reduce the data
        :param access_control: Access control parameters to limit the scope of the query
        :return: True is delete successful
        """
        query_obj = self._build_query(query, filters=filters, access_control=access_control).to_dict()
        success = self.delete_by_search_object(query=query_obj, sort=sort, max_docs=max_docs, refresh=refresh)
        return success

    def delete_by_search_object(self: Self, query: dict, sort=None, max_docs=None, refresh=None):
        """Delete the underlying documents matching the query object.
        Returns true if the documents were in fact properly deleted.

        :param query: Query object following elasticsearch request structure
        :param workers: Number of workers used for deletion if basic currency delete is used
        :return: True is delete successful
        """
        info = self._delete_async(
            self.name, query=query, sort=sort_str(parse_sort(sort)), max_docs=max_docs, refresh=refresh
        )
        return info.get("deleted", 0) != 0

    def _create_scripts_from_operations(self: Self, operations: Sequence[Sequence[Any] | OdmUpdateOperation]):
        op_sources: list[str] = []
        op_params: dict[str, Any] = {}
        val_id = 0
        for op, doc_key, value in operations:
            source_path = "ctx._source" + "".join(f"[{json.dumps(component)}]" for component in doc_key.split("."))
            if op == self.UPDATE_SET:
                op_sources.append(f"{source_path} = params.value{val_id}")
                op_params[f"value{val_id}"] = value
            elif op == self.UPDATE_DELETE:
                op_sources.append(f"{source_path}.remove(params.value{val_id})")
                op_params[f"value{val_id}"] = value
            elif op == self.UPDATE_APPEND:
                op_sources.append(f"{source_path}.add(params.value{val_id})")
                op_params[f"value{val_id}"] = value
            elif op == self.UPDATE_APPEND_IF_MISSING:
                script = (
                    f"if ({source_path}.indexOf(params.value{val_id}) == -1) "
                    f"{{{source_path}.add(params.value{val_id})}}"
                )
                op_sources.append(script)
                op_params[f"value{val_id}"] = value
            elif op == self.UPDATE_REMOVE:
                script = (
                    f"if ({source_path}.indexOf(params.value{val_id}) != -1) "
                    f"{{{source_path}.remove({source_path}.indexOf(params.value{val_id}))}}"
                )
                op_sources.append(script)
                op_params[f"value{val_id}"] = value
            elif op == self.UPDATE_INC:
                op_sources.append(f"{source_path} += params.value{val_id}")
                op_params[f"value{val_id}"] = value
            elif op == self.UPDATE_DEC:
                op_sources.append(f"{source_path} -= params.value{val_id}")
                op_params[f"value{val_id}"] = value
            elif op == self.UPDATE_MAX:
                script = (
                    f"if ({source_path} == null || "
                    f"{source_path}.compareTo(params.value{val_id}) < 0) "
                    f"{{{source_path} = params.value{val_id}}}"
                )
                op_sources.append(script)
                op_params[f"value{val_id}"] = value
            elif op == self.UPDATE_MIN:
                script = (
                    f"if ({source_path} == null || "
                    f"{source_path}.compareTo(params.value{val_id}) > 0) "
                    f"{{{source_path} = params.value{val_id}}}"
                )
                op_sources.append(script)
                op_params[f"value{val_id}"] = value

            val_id += 1

        joined_sources = """;\n""".join(op_sources)

        return {
            "lang": "painless",
            "source": joined_sources.replace("};\n", "}\n"),
            "params": op_params,
        }

    def _validate_operations(self: Self, operations: list[OdmUpdateOperation]):
        """Validate the different operations received for a partial update

        :param operations: list of operation tuples
        :raises: DatastoreException if operation not valid
        """
        for _, doc_key, _ in operations:
            if doc_key in ACCESS_FIELDS:
                raise DataStoreException(
                    f"Hidden access field {doc_key} is derived from classification and cannot be updated directly."
                )

        ret_ops: list[tuple[str, str, Any]] = []
        for op, doc_key, value in operations:
            classification_parts: dict[str, Any] = {}
            if op not in self.UPDATE_OPERATIONS:
                raise DataStoreException(f"Not a valid Update Operation: {op}")

            if self.model_class:
                # DataStoreException is not a ValueError, so explicit rejections below propagate unchanged.
                # Pydantic's ValidationError is a ValueError subclass.
                try:
                    if op == self.UPDATE_DELETE:
                        definition = model_registry.flat_field_view(self.model_class, show_compound=True).get(doc_key)
                        if definition is None or definition.metadata is None or definition.metadata.kind != "Mapping":
                            raise DataStoreException(f"Invalid field for DELETE operation: {doc_key}")
                        value = TypeAdapter(str).validate_python(value)
                        if not mapping_key_sanitizer(definition.metadata).fullmatch(value):
                            raise DataStoreException(f"Invalid value for field {doc_key}: {value}")
                    elif op == self.UPDATE_SET and doc_key == "classification":
                        classification_parts = partial_primitives(self.model_class, {"classification": value})
                        value = classification_parts.pop("classification")
                    else:
                        value = validate_field_value(
                            self.model_class, doc_key, value, list_item=op in self.LIST_ITEM_OPERATIONS
                        )
                except (AttributeError, TypeError, ValueError) as error:
                    message = str(error)
                    if not message.startswith("Invalid field for model:"):
                        message = f"Invalid value for field {doc_key}: {value}"
                    raise DataStoreException(message) from error

            ret_ops.append((op, doc_key, value))
            # Only populated for a classification SET; carries the derived hidden access fields.
            ret_ops.extend(
                (self.UPDATE_SET, name, classification_parts[name])
                for name in ACCESS_FIELDS
                if name in classification_parts
            )

        return ret_ops

    def update(self: Self, key, operations, version=None, refresh=None):
        """This function performs an atomic update on some fields from the
        underlying documents referenced by the id using a list of operations.

        Operations supported by the update function are the following:
        INTEGER ONLY: Increase and decreased value
        LISTS ONLY: Append and remove items
        ALL TYPES: Set value

        :param key: ID of the document to modify
        :param operations: List of tuple of operations e.q. [(SET, document_key, operation_value), ...]
        :return: True is update successful
        """
        operations = self._validate_operations(operations)
        script = self._create_scripts_from_operations(operations)
        index = self.name
        seq_no = None
        primary_term = None

        if version is None and self.ilm_config:
            _, version = self.get(key, as_obj=False, version=True)

        if version == CREATE_TOKEN:
            return False
        if version:
            index, seq_no, primary_term = self.get_version_write_target(version)

        try:
            res = response_body(
                self.with_retries(
                    self.datastore.client.update,
                    index=index,
                    id=key,
                    script=script,
                    if_seq_no=seq_no,
                    if_primary_term=primary_term,
                    raise_conflicts=bool(seq_no and primary_term),
                    refresh=refresh,
                )
            )
            return (
                res["result"] == "updated",
                (
                    f"{res['_index']}---{res['_seq_no']}---{res['_primary_term']}"
                    if self.ilm_config
                    else f"{res['_seq_no']}---{res['_primary_term']}"
                ),
            )
        except elasticsearch.NotFoundError as e:
            logger.warning("Update - elasticsearch.NotFoundError: %s %s", e.message, e.info)
        except elasticsearch.BadRequestError as e:
            logger.warning("Update - elasticsearch.BadRequestError: %s %s", e.message, e.info)
            return False
        except VersionConflictException as e:
            logger.warning("Update - elasticsearch.ConflictError: %s", e.message)
            raise
        except Exception as e:
            logger.warning("Update - Generic Exception: %s", str(e))
            return False

        return False

    def update_by_query(
        self: Self,
        query: str,
        operations: list[OdmUpdateOperation],
        filters: list[str] | None = None,
        access_control: str | None = None,
        max_docs: int | None = None,
        refresh: Literal["true", "false", "wait_for"] | None = None,
    ) -> int:
        """This function performs an atomic update on some fields from the
        underlying documents matching the query and the filters using a list of operations.

        Operations supported by the update function are the following:
        INTEGER ONLY: Increase and decreased value
        LISTS ONLY: Append and remove items
        ALL TYPES: Set value

        :param access_control:
        :param filters: Filter queries to reduce the data
        :param query: Query to find the matching documents
        :param operations: List of tuple of operations e.q. [(SET, document_key, operation_value), ...]
        :return: True is update successful
        """
        script = self._create_scripts_from_operations(self._validate_operations(operations))
        query_obj = self._build_query(query, filters=filters, access_control=access_control).to_dict()

        try:
            res = self._update_async(
                self.name,
                script=script,
                query=query_obj,
                max_docs=max_docs,
                refresh=refresh,
            )
        except Exception:
            return False

        return res["updated"]

    def _expand_fl(self: Self, fl: str) -> str:
        """Expand wildcard patterns in a field list string using the model's flat_fields.

        For each comma-separated entry in `fl`, if the entry contains a `*`, it is treated
        as a glob-style wildcard pattern and matched against all fields returned by
        ``flat_fields()``.  Entries without wildcards are kept as-is.

        Args:
            fl: Comma-separated list of field names, optionally containing ``*`` wildcards
                (e.g. ``"howler.*,event.start"``).

        Returns:
            A comma-separated string of expanded field names.  If no model class is
            associated with this collection the original ``fl`` string is returned
            unchanged.
        """
        if not self.model_class or "*" not in fl:
            return fl

        patterns = [p.strip() for p in fl.split(",") if p.strip()]
        return ",".join(sorted(expand_field_patterns(self.model_class, patterns, preserve_all=True)))

    def _format_output(
        self: Self, result: dict[str, Any], fields: str | list[str] | None = None, as_obj: bool = True
    ) -> Any:
        # Getting search document data
        extra_fields = deepcopy(result.get("fields", {}))
        source_data = cast("dict[str, Any] | None", deepcopy(result.get("_source")))

        item_id = result["_id"]

        if self.model_class:
            requested_fields = fields
            if not fields:
                fields = list(self.stored_fields.keys())
                fields.append("id")
            elif isinstance(fields, str):
                fields = fields.split(",")

            extra_fields = _strip_lists(self.model_class, extra_fields)
            source_data = source_data or {}
            source_data = recursive_update(source_data, extra_fields, allow_recursion=False)
            source_data = {
                key: value for key, value in source_data.items() if key not in MODEL_BANNED_FIELDS and key != "id"
            }

            if as_obj:
                return self.normalize(
                    source_data,
                    as_obj=True,
                    partial=requested_fields is None or "*" not in fields,
                    metadata=_response_metadata(result, doc_id=item_id),
                    read=True,
                )

            if "id" in fields:
                source_data["id"] = item_id
            if "_index" in fields and "_index" in result:
                source_data["_index"] = result["_index"]

        if isinstance(fields, str):
            fields = fields.split(",")

        if source_data is None:
            source_data = {}

        if fields is None or "*" in fields or "id" in fields:
            source_data["id"] = [item_id]

        if fields is None or "*" in fields:
            return source_data

        mapping_paths = {
            path
            for path, definition in self.stored_fields.items()
            if definition.metadata is not None and definition.metadata.kind == "Mapping"
        }
        return prune(source_data, fields, mapping_paths)

    def _search(self: Self, args=None, deep_paging_id=None, track_total_hits=None):
        if args is None:
            args = []

        parsed_values = deepcopy(self.DEFAULT_SEARCH_VALUES)

        # TODO: we should validate values for max rows, group length, history length...
        for key, value in args:
            if key not in parsed_values:
                all_args = "; ".join(f"{field_name}={field_value}" for field_name, field_value in args)
                raise HowlerValueError(f"Unknown query argument: {key} {value} of [{all_args}]")

            parsed_values[key] = value

        source = cast(Any, parsed_values["field_list"] or list(self.stored_fields.keys()))

        search = (
            dsl.Search()
            .query(
                self._build_query(
                    parsed_values["query"],
                    filters=parsed_values["filters"],
                    default_field=parsed_values["df"],
                )
            )
            .source(source)
            .sort(*(parse_sort(parsed_values["sort"]) or []))
            .extra(from_=parsed_values["start"], size=parsed_values["rows"])
        )

        if parsed_values["script_fields"]:
            search = search.script_fields(
                **{
                    name: {"script": {"lang": "painless", "source": script}}
                    for name, script in parsed_values["script_fields"]
                }
            )

        if parsed_values["timeout"]:
            search = search.extra(timeout=parsed_values["timeout"])

        if track_total_hits and deep_paging_id is None:
            search = search.extra(track_total_hits=track_total_hits)

        if parsed_values["group_active"]:
            search = search.collapse(
                parsed_values["group_field"],
                inner_hits={
                    "name": "group",
                    "_source": source,
                    "size": parsed_values["group_limit"],
                    "sort": parse_sort(parsed_values["group_sort"]) or [{parsed_values["group_field"]: "asc"}],
                },
            )

        # Aggregations are added in place, so they must come after the last cloning call above
        if parsed_values["histogram_active"]:
            interval_type = "fixed_interval" if parsed_values["histogram_type"] == "date_histogram" else "interval"
            search.aggs.bucket(
                "histogram",
                parsed_values["histogram_type"],
                field=parsed_values["histogram_field"],
                min_doc_count=parsed_values["histogram_mincount"],
                extended_bounds={"min": parsed_values["histogram_start"], "max": parsed_values["histogram_end"]},
                **{interval_type: parsed_values["histogram_gap"]},
            )

        field_script = parsed_values["field_script"]
        if parsed_values["facet_active"]:
            for field in parsed_values["facet_fields"]:
                if field_script:
                    search.aggs.bucket(
                        field,
                        "terms",
                        script={"source": field_script},
                        min_doc_count=parsed_values["facet_mincount"],
                    )
                else:
                    search.aggs.bucket(
                        field,
                        "terms",
                        field=field,
                        min_doc_count=parsed_values["facet_mincount"],
                        size=parsed_values["rows"],
                    )

        if parsed_values["stats_active"]:
            for field in parsed_values["stats_fields"]:
                if field_script:
                    search.aggs.metric(f"{field}_stats", "stats", script={"source": field_script})
                else:
                    search.aggs.metric(f"{field}_stats", "stats", field=field)

        if parsed_values["aggregations"]:
            cluster_settings = self.datastore.client.cluster.get_settings(include_defaults=True, flat_settings=True)
            flattened_settings = {
                **cluster_settings["defaults"],
                **cluster_settings["transient"],
                **cluster_settings["persistent"],
            }
            max_buckets = int(flattened_settings["search.max_buckets"])
            for agg_name, agg_args in parsed_values["aggregations"]:
                if any("size" in agg_def and agg_def["size"] > max_buckets for agg_def in agg_args.values()):
                    # verify the size of the agg query doesn't exceed the max
                    warnings.warn(
                        f"Aggregation {agg_name} has a size argument higher than the maximum allowed "
                        f"buckets of the cluster ({max_buckets}). Skipping aggregation."
                    )
                    continue
                search.aggs.bucket(f"{self.CUSTOM_AGG_PREFIX}{agg_name}", dsl.A(agg_args))

        scroll_params: dict[str, Any] = {"scroll": self.SCROLL_TIMEOUT} if deep_paging_id is not None else {}
        query_body = search.to_dict()

        try:
            if deep_paging_id is not None and not deep_paging_id == "*":
                # Get the next page
                result = self.with_retries(
                    self.datastore.client.scroll,
                    scroll_id=deep_paging_id,
                    **scroll_params,
                )
            else:
                # Run the query
                result = self.with_retries(
                    self.datastore.client.search,
                    index=self.name,
                    **scroll_params,
                    **query_body,
                )

            return result
        except (
            elasticsearch.ConnectionError,
            elasticsearch.ConnectionTimeout,
        ) as error:
            raise SearchRetryException(f"collection: {self.name}, query: {query_body}, error: {str(error)}")

        except (elasticsearch.TransportError, elasticsearch.RequestError) as e:
            raise SearchException(self._get_error_reason(e)) from e

        except Exception as error:
            raise SearchException(f"collection: {self.name}, query: {query_body}, error: {str(error)}")

    @overload
    def search(
        self: Self,
        query: str | None,
        as_obj: Literal[True] = True,
        offset: int = 0,
        rows: int | None = None,
        sort: typing.Any = None,
        fl: str | None = None,
        timeout: int | None = None,
        filters: list[str] | str | None = None,
        access_control: typing.Any = None,
        deep_paging_id: str | None = None,
        track_total_hits: bool = False,
        script_fields: list[str] = [],
        *,
        aggregations: None = None,
    ) -> SearchResult[ModelType]: ...  # codeql[py/ineffectual-statement]

    @overload
    def search(
        self: Self,
        query: str | None,
        as_obj: Literal[False],
        offset: int = 0,
        rows: int | None = None,
        sort: typing.Any = None,
        fl: str | None = None,
        timeout: int | None = None,
        filters: list[str] | str | None = None,
        access_control: typing.Any = None,
        deep_paging_id: str | None = None,
        track_total_hits: bool = False,
        script_fields: list[str] = [],
        *,
        aggregations: None = None,
    ) -> SearchResult[dict[str, typing.Any]]: ...  # codeql[py/ineffectual-statement]

    @overload
    def search(
        self: Self,
        query: str | None,
        as_obj: Literal[True] = True,
        offset: int = 0,
        rows: int | None = None,
        sort: typing.Any = None,
        fl: str | None = None,
        timeout: int | None = None,
        filters: list[str] | str | None = None,
        access_control: typing.Any = None,
        deep_paging_id: str | None = None,
        track_total_hits: bool = False,
        script_fields: list[str] = [],
        *,
        aggregations: list[tuple[str, dict[str, Any]]],
    ) -> AggSearchResult[ModelType]: ...  # codeql[py/ineffectual-statement]

    @overload
    def search(
        self: Self,
        query: str | None,
        as_obj: Literal[False],
        offset: int = 0,
        rows: int | None = None,
        sort: typing.Any = None,
        fl: str | None = None,
        timeout: int | None = None,
        filters: list[str] | str | None = None,
        access_control: typing.Any = None,
        deep_paging_id: str | None = None,
        track_total_hits: bool = False,
        script_fields: list[str] = [],
        *,
        aggregations: list[tuple[str, dict[str, Any]]],
    ) -> AggSearchResult[dict[str, typing.Any]]: ...  # codeql[py/ineffectual-statement]

    def search(
        self: Self,
        query,
        as_obj=True,
        offset=0,
        rows=None,
        sort=None,
        fl=None,
        timeout=None,
        filters=None,
        access_control=None,
        deep_paging_id=None,
        track_total_hits=None,
        script_fields=[],
        *,
        aggregations=None,
    ):
        """This function should perform a search through the datastore and return a
        search result object that consist on the following::

            {
                "offset": 0,      # Offset in the search index
                "rows": 25,       # Number of document returned per page
                "total": 123456,  # Total number of documents matching the query
                "items": [        # List of dictionary where each keys are one of
                    {             #   the field list parameter specified
                        fl[0]: value,
                        ...
                        fl[x]: value
                    }, ...]
            }

        If aggregations are provided the search result will include an additional field::

            {
                "aggregations": {       # Dictionary where the keys are the keys of the `aggregations` parameter
                    "agg_name": {...}   #   and the values are the results of the aggregations
                }
            }

        :param script_fields: List of name/script tuple of fields to be evaluated at runtime
        :param track_total_hits: Return to total matching document count
        :param deep_paging_id: ID of the next page during deep paging searches
        :param as_obj: Return objects instead of dictionaries
        :param query: lucene query to search for
        :param offset: offset at which you want the results to start at (paging)
        :param rows: number of items that the search function should return
        :param sort: field to sort the data with
        :param fl: list of fields to return from the search
        :param timeout: maximum time of execution
        :param filters: additional queries to run on the original query to reduce the scope
        :param access_control: access control parameters to limiti the scope of the query
        :param aggregations: optional list of arbitrary aggregations to run alongside the query
            structured the same way as the es rest query aggs field
        :return: a search result object
        """
        if offset is None:
            offset = self.DEFAULT_OFFSET

        if rows is None:
            rows = self.DEFAULT_ROW_SIZE

        if sort is None:
            sort = self.DEFAULT_SORT

        if filters is None:
            filters = []
        elif isinstance(filters, str):
            filters = [filters]

        if access_control:
            filters.append(access_control)

        args = [
            ("query", query),
            ("start", offset),
            ("rows", rows),
            ("sort", sort),
            ("df", self.DEFAULT_SEARCH_FIELD),
        ]

        if fl:
            fl = self._expand_fl(fl)
            field_list = fl.split(",")
            args.append(("field_list", field_list))
        else:
            field_list = None

        if timeout:
            args.append(("timeout", f"{timeout}ms"))

        if filters:
            args.append(("filters", filters))

        if script_fields:
            args.append(("script_fields", script_fields))

        if aggregations:
            args.append(("aggregations", aggregations))

        result = self._search(
            args,
            deep_paging_id=deep_paging_id,
            track_total_hits=track_total_hits,
        )

        ret_data: SearchResult | AggSearchResult
        ret_data = {
            "offset": int(offset),
            "rows": int(rows),
            "total": total_hits_value(result["hits"]["total"]),
            "items": [self._format_output(doc, field_list, as_obj=as_obj) for doc in result["hits"]["hits"]],
        }

        if aggregations:
            ret_data = {
                **ret_data,
                "aggregations": {
                    k[len(self.CUSTOM_AGG_PREFIX) :]: v
                    for k, v in result.get("aggregations", {}).items()
                    if k.startswith(self.CUSTOM_AGG_PREFIX)
                },
            }

        new_deep_paging_id = result.get("_scroll_id", None)

        # Check if the scroll is finished and close it
        if deep_paging_id is not None and new_deep_paging_id is None:
            try:
                self.with_retries(
                    self.datastore.client.clear_scroll,
                    scroll_id=[deep_paging_id],
                )
            except elasticsearch.exceptions.NotFoundError:
                pass

        # Check if we can tell from inspection that we have finished the scroll
        if new_deep_paging_id is not None and len(ret_data["items"]) < ret_data["rows"]:
            try:
                self.with_retries(
                    self.datastore.client.clear_scroll,
                    scroll_id=[new_deep_paging_id],
                )
            except elasticsearch.exceptions.NotFoundError:
                pass
            new_deep_paging_id = None

        if new_deep_paging_id is not None:
            ret_data["next_deep_paging_id"] = new_deep_paging_id

        return ret_data

    @overload
    def stream_search(
        self: Self,
        query: str,
        fl: str | None = None,
        filters: list[str] | str | None = None,
        access_control: str | None = None,
        item_buffer_size: int = 200,
        *,
        as_obj: Literal[True] = True,
    ) -> typing.Generator[ModelType, None, None]: ...  # codeql[py/ineffectual-statement]

    @overload
    def stream_search(
        self: Self,
        query: str,
        fl: str | None = None,
        filters: list[str] | str | None = None,
        access_control: str | None = None,
        item_buffer_size: int = 200,
        *,
        as_obj: Literal[False],
    ) -> typing.Generator[dict[str, typing.Any], None, None]: ...  # codeql[py/ineffectual-statement]

    def stream_search(
        self: Self,
        query: str,
        fl: str | None = None,
        filters: list[str] | str | None = None,
        access_control: str | None = None,
        item_buffer_size: int = 200,
        as_obj: bool = True,
    ):
        """This function should perform a search through the datastore and stream
        all related results as a dictionary of key value pair where each keys
        are one of the field specified in the field list parameter.

        >>> # noinspection PyUnresolvedReferences
        >>> {
        >>>     fl[0]: value,
        >>>     ...
        >>>     fl[x]: value
        >>> }

        :param as_obj: Return objects instead of dictionaries
        :param query: lucene query to search for
        :param fl: list of fields to return from the search
        :param filters: additional queries to run on the original query to reduce the scope
        :param access_control: access control parameters to run the query with
        :param buffer_size: number of items to buffer with each search call
        :return: a generator of dictionary of field list results
        """
        if item_buffer_size > 2000 or item_buffer_size < 50:
            raise SearchException("Variable item_buffer_size must be between 50 and 2000.")

        source = list(self.stored_fields.keys())
        if fl:
            fl = self._expand_fl(fl)
            source = fl.split(",")

        query_expression = self._build_query(
            query,
            filters=filters,
            access_control=access_control,
            default_field=self.DEFAULT_SEARCH_FIELD,
        ).to_dict()
        sort = parse_sort(self.datastore.DEFAULT_SORT)

        for value in self.scan_with_retry(
            query=query_expression,
            sort=sort,
            source=source,
            index=self.name,
            size=item_buffer_size,
        ):
            # Unpack the results, ensure the id is always set
            yield self._format_output(value, fl, as_obj=as_obj)

    def raw_eql_search(
        self: Self,
        eql_query: str,
        fl: str | None = None,
        filters: list[str] | str | None = None,
        rows: int | None = None,
        timeout: int | None = None,
        as_obj=True,
    ):
        parsed_filters = self._build_query("*:*", filters=filters).to_dict()

        if not fl:
            fl = "howler.id"
        else:
            fl = self._expand_fl(fl)

        if rows is None:
            rows = 5

        fields = [{"field": f} for f in fl.split(",")]

        timestamp_field = "timestamp"
        if self.model_class is not None:
            model_fields = model_registry.flat_fields(self.model_class)
            if "timestamp" not in model_fields and "created" in model_fields:
                timestamp_field = "created"

        try:
            response = self.with_retries(
                self.datastore.client.eql.search,
                index=self.name,
                timestamp_field=timestamp_field,
                query=eql_query,
                fields=fields,
                filter=parsed_filters,
                size=rows,
                wait_for_completion_timeout=(f"{timeout}ms" if timeout is not None else None),
                allow_partial_search_results=True,
                allow_partial_sequence_results=False,
            )
            result = _complete_eql_response(response)

            ret_data: dict[str, Any] = {
                "rows": int(rows),
                "total": total_hits_value(result["hits"]["total"]),
                "items": [
                    self._format_output(doc, fl.split(","), as_obj=as_obj) for doc in result["hits"].get("events", [])
                ],
                "sequences": [
                    [self._format_output(doc, fl.split(","), as_obj=as_obj) for doc in sequence.get("events", [])]
                    for sequence in result["hits"].get("sequences", [])
                ],
            }

            return ret_data

        except SearchException:
            raise
        except (elasticsearch.TransportError, elasticsearch.RequestError) as e:
            raise SearchException(self._get_error_reason(e)) from e
        except Exception as error:
            raise SearchException(f"collection: {self.name}, error: {str(error)}")

    def keys(self: Self, access_control=None):
        """This function streams the keys of all the documents of this collection.

        :param access_control: access control parameter to limit the scope of the key scan
        :return: a generator of keys
        """
        for item in self.stream_search("id:*", fl="id", access_control=access_control):
            if item is None:
                continue

            try:
                yield cast(Any, item).meta.id
            except AttributeError:
                value = cast(Any, item)["id"]
                if isinstance(value, list):
                    yield from value
                else:
                    yield value

    def _validate_steps_count(self: Self, start, end, gap):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")

            gaps_count = None
            ret_type: type | None = None

            try:
                start = int(start)
                end = int(end)
                gap = int(gap)

                gaps_count = int((end - start) / gap)
                ret_type = int
            except ValueError:
                pass

            if gaps_count is None and isinstance(gap, str):
                try:
                    t_gap = gap.strip("+").strip("-")

                    parsed_start = dm(self.datastore.to_pydatemath(start)).int_timestamp
                    parsed_end = dm(self.datastore.to_pydatemath(end)).int_timestamp
                    parsed_gap = dm(self.datastore.to_pydatemath(f"+{t_gap}")).int_timestamp - dm("now").int_timestamp

                    gaps_count = int((parsed_end - parsed_start) / parsed_gap)
                    ret_type = str
                except (DateMathException, AttributeError):
                    pass

            if gaps_count is None:
                raise SearchException(
                    "Could not parse histogram ranges. Either you've mix integer and dates values or you "
                    f"have invalid date math values. (start='{start}', end='{end}', gap='{gap}')"
                )

            if gaps_count > self.MAX_FACET_LIMIT:
                raise SearchException(
                    f"Histograms are limited to a maximum of {self.MAX_FACET_LIMIT} steps. "
                    f"Current settings would generate {gaps_count} steps"
                )
            return ret_type

    def count(
        self: Self,
        query: str,
        filters: list[str] | str | None,
        access_control: str | None = None,
    ):
        """This function should perform a count operation through the datastore and return a
        search result object that consists of the following:

            {
                "count": 123456,  # Total number of documents matching the query
            }

        :param query: lucene query to search for
        :param access_control: access control parameters to limit the scope of the query
        :return: a count result object
        """
        query_body = self._build_query(query, filters=filters, access_control=access_control).to_dict()

        result = self.with_retries(self.datastore.client.count, index=self.name, query=query_body)

        ret_data: dict[str, Any] = {
            "count": result["count"],
        }

        return ret_data

    def histogram(
        self: Self,
        field,
        start,
        end,
        gap,
        query="id:*",
        mincount=None,
        filters=None,
        access_control=None,
    ):
        type_modifier = self._validate_steps_count(start, end, gap)
        start = type_modifier(start)
        end = type_modifier(end)
        gap = type_modifier(gap)

        if mincount is None:
            mincount = 1

        if filters is None:
            filters = []
        elif isinstance(filters, str):
            filters = [filters]
        filters.append(f"{field}:[{start} TO {end}]")

        args = [
            ("query", query),
            ("histogram_active", True),
            ("histogram_field", field),
            (
                "histogram_type",
                "date_histogram" if isinstance(gap, str) else "histogram",
            ),
            (
                "histogram_gap",
                gap.strip("+").strip("-") if isinstance(gap, str) else gap,
            ),
            ("histogram_mincount", mincount),
            ("histogram_start", start),
            ("histogram_end", end),
        ]

        if access_control:
            filters.append(access_control)

        if filters:
            args.append(("filters", filters))

        result = self._search(args)

        # Convert the histogram into a dictionary
        return {
            type_modifier(row.get("key_as_string", row["key"])): row["doc_count"]
            for row in result["aggregations"]["histogram"]["buckets"]
        }

    def facet(
        self: Self,
        field,
        query=None,
        prefix=None,
        contains=None,
        ignore_case=False,
        sort=None,
        rows=10,
        mincount=None,
        filters=None,
        access_control=None,
        field_script=None,
    ):
        if not query:
            query = "id:*"

        if not mincount:
            mincount = 1

        if filters is None:
            filters = []
        elif isinstance(filters, str):
            filters = [filters]

        args = [
            ("query", query),
            ("facet_active", True),
            ("facet_fields", [field]),
            ("facet_mincount", mincount),
            ("rows", rows),
        ]

        # TODO: prefix, contains, ignore_case, sort

        if access_control:
            filters.append(access_control)

        if filters:
            args.append(("filters", filters))

        if field_script:
            args.append(("field_script", field_script))

        result = self._search(args)

        # Convert the histogram into a dictionary
        return {
            row.get("key_as_string", row["key"]): row["doc_count"] for row in result["aggregations"][field]["buckets"]
        }

    def stats(
        self: Self,
        field,
        query="id:*",
        filters=None,
        access_control=None,
        field_script=None,
    ):
        if filters is None:
            filters = []
        elif isinstance(filters, str):
            filters = [filters]

        args = [
            ("query", query),
            ("stats_active", True),
            ("stats_fields", [field]),
            ("rows", 0),
        ]

        if access_control:
            filters.append(access_control)

        if filters:
            args.append(("filters", filters))

        if field_script:
            args.append(("field_script", field_script))

        result = self._search(args)
        return result["aggregations"][f"{field}_stats"]

    def grouped_search(
        self: Self,
        group_field,
        query="id:*",
        offset=0,
        sort=None,
        group_sort=None,
        fl=None,
        limit=1,
        rows=None,
        filters=None,
        access_control=None,
        as_obj=True,
        track_total_hits=False,
    ):
        if rows is None:
            rows = self.DEFAULT_ROW_SIZE

        if sort is None:
            sort = self.DEFAULT_SORT

        if group_sort is None:
            group_sort = self.DEFAULT_SORT

        if filters is None:
            filters = []
        elif isinstance(filters, str):
            filters = [filters]

        args = [
            ("query", query),
            ("group_active", True),
            ("group_field", group_field),
            ("group_limit", limit),
            ("group_sort", group_sort),
            ("start", offset),
            ("rows", rows),
            ("sort", sort),
        ]

        filters.append(f"{group_field}:*")

        if fl:
            fl = self._expand_fl(fl)
            field_list = fl.split(",")
            args.append(("field_list", field_list))
        else:
            field_list = None

        if access_control:
            filters.append(access_control)

        if filters:
            args.append(("filters", filters))

        result = self._search(args, track_total_hits=track_total_hits)

        return {
            "offset": offset,
            "rows": rows,
            "total": total_hits_value(result["hits"]["total"]),
            "items": [
                {
                    "value": collapsed["fields"][group_field][0],
                    "total": total_hits_value(collapsed["inner_hits"]["group"]["hits"]["total"]),
                    "items": [
                        self._format_output(row, field_list, as_obj=as_obj)
                        for row in collapsed["inner_hits"]["group"]["hits"]["hits"]
                    ],
                }
                for collapsed in result["hits"]["hits"]
            ],
        }

    @staticmethod
    def _get_odm_type(ds_type: str) -> str:
        return {"nested": "flattenedobject", "text_fuzzy": "keyword"}.get(ds_type, ds_type.lower())

    @staticmethod
    def _flatten_mapping_properties(props: dict[str, Any], *, include_objects: bool = False) -> dict[str, Any]:
        """Flatten a raw ES mapping ``properties`` tree into dotted leaf entries.

        Compound object sub-schemas (with their own ``properties``) are recursively inlined
        under dotted paths; a materialized dynamic-key entry (e.g. a live ``labels.some_key``
        created by a document) is indistinguishable from - and handled identically to - a
        statically declared compound field, matching the legacy behavior exactly.
        """
        out: dict[str, Any] = {}
        for name, value in props.items():
            if "properties" in value:
                if include_objects:
                    out[name] = {"type": "object", **{k: v for k, v in value.items() if k != "properties"}}
                for child, cprops in ESCollection._flatten_mapping_properties(
                    value["properties"], include_objects=include_objects
                ).items():
                    out[name + "." + child] = cprops
            elif "type" in value:
                out[name] = value
            else:
                raise HowlerValueError("Unknown field data " + str(props))
        return out

    def fields(self: Self, skip_mapping_children: bool = False) -> dict[str, FieldDescription]:
        """Return all live index fields, enriched with model metadata when available."""
        model_fields: ABCMapping[str, FieldDefinition] = (
            model_registry.flat_field_view(self.model_class) if self.model_class else {}
        )
        if self.model_class:
            flattened_by_index, all_paths = self._live_mapping_properties()
            paths = sorted(all_paths)
            caps_fields = self._live_field_capabilities()
        else:
            data = self.with_retries(self.datastore.client.indices.get, index=self.name)
            index_name = next(iter(data))
            flattened = self._flatten_mapping_properties(data[index_name]["mappings"].get("properties", {}))
            flattened_by_index = {index_name: flattened}
            paths = list(flattened)
            caps_fields = {}

        collection_data: dict[str, FieldDescription] = {}
        for path in paths:
            if path.startswith("_") or "//" in path or not self.FIELD_SANITIZER.match(path):
                continue
            properties = self._reconciled_property(path, flattened_by_index)
            capabilities = self._reconciled_capability(path, caps_fields)
            definition = model_fields.get(path)
            parent_path = path.rpartition(".")[0]
            parent = model_fields.get(parent_path)
            if parent and parent.metadata and parent.metadata.kind in schema.DYNAMIC_KEY_KINDS:
                # The first materialized key describes the Mapping and, if requested, its representative child.
                if parent_path in collection_data:
                    continue
                collection_data[parent_path] = self._describe_field(
                    properties, capabilities, parent, mapping_summary=True
                )
                if skip_mapping_children:
                    continue
                definition = parent
            collection_data[path] = self._describe_field(properties, capabilities, definition)

        collection_data.pop("id", None)
        return collection_data

    def _live_mapping_properties(self) -> tuple[dict[str, dict[str, Any]], set[str]]:
        """Return per-index flattened mapping properties and the union of all dotted paths."""
        data = response_body(self.with_retries(self.datastore.client.indices.get_mapping, index=self.name))
        return self._mapping_properties(data)

    def _mapping_properties(self, data: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], set[str]]:
        """Flatten mapping properties from an already-fetched mapping response."""
        flattened_by_index: dict[str, dict[str, Any]] = {}
        all_paths: set[str] = set()
        for index_name, index_data in data.items():
            flattened = self._flatten_mapping_properties(index_data.get("mappings", {}).get("properties", {}))
            flattened_by_index[index_name] = flattened
            all_paths.update(flattened.keys())
        return flattened_by_index, all_paths

    def _reconciled_property(
        self, p_name: str, flattened_by_index: dict[str, dict[str, Any]], *, addition: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Return a field's mapping body, raising if it conflicts across backing indices."""
        bodies = [flattened[p_name] for flattened in flattened_by_index.values() if p_name in flattened]
        if addition is not None and len(bodies) < len(flattened_by_index):
            bodies.append(addition)
        if not bodies:
            return {}
        if any(
            body != bodies[0] and normalized_field_mapping(body) != normalized_field_mapping(bodies[0])
            for body in bodies[1:]
        ):
            distinct = {json.dumps(body, sort_keys=True, default=str) for body in bodies}
            raise HowlerRuntimeError(
                f"Field {p_name} has conflicting mappings across indices for collection {self.name}: {sorted(distinct)}"
            )
        return bodies[0]

    def _live_field_capabilities(self, index: str | None = None) -> dict[str, dict[str, Any]]:
        """Return capabilities for discovery across the alias or validation of one physical index."""
        response = self.with_retries(self.datastore.client.field_caps, index=index or self.name, fields="*")
        body = response_body(response)
        if index is not None and (
            body.get("failures")
            or index not in body.get("indices", [index])
            or not isinstance(body.get("fields"), dict)
        ):
            raise HowlerRuntimeError(f"Incomplete field capabilities for physical index {index}")
        return dict(body.get("fields", {}))

    def _reconciled_capability(self, p_name: str, caps_fields: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
        """Return a field's single capability body, raising if it is ambiguous/conflicting."""
        caps = caps_fields.get(p_name)
        if not caps:
            return None
        if len(caps) > 1:
            raise HowlerRuntimeError(
                f"Field {p_name} has conflicting types across indices for collection {self.name}: {sorted(caps)}"
            )
        return next(iter(caps.values()))

    @staticmethod
    def _describe_type(p_val: dict[str, Any], type_caps: dict[str, Any] | None) -> str:
        source = p_val.get("analyzer") or p_val.get("type")
        if source is None and type_caps is not None:
            source = type_caps.get("type")
        return ESCollection._get_odm_type(source or "keyword")

    @staticmethod
    def _describe_indexed(p_val: dict[str, Any], type_caps: dict[str, Any] | None) -> bool:
        if type_caps is not None and "searchable" in type_caps:
            return bool(type_caps["searchable"])
        return p_val.get("index", p_val.get("enabled", True))

    def _describe_field(
        self,
        properties: dict[str, Any],
        capabilities: dict[str, Any] | None,
        definition: FieldDefinition | None,
        *,
        mapping_summary: bool = False,
    ) -> FieldDescription:
        """Combine the live Elasticsearch field with its declared Howler metadata."""
        metadata = definition.metadata if definition else None
        # A Mapping summary exposes the constraints on its values but describes the parent itself.
        constraints = (
            field_metadata(schema.mapping_value_annotation(definition)) if mapping_summary and definition else metadata
        )
        options = dict(constraints.options) if constraints else {}
        result: FieldDescription = {
            "default": self.DEFAULT_SEARCH_FIELD in properties.get("copy_to", []),
            "indexed": self._describe_indexed(properties, capabilities),
            "list": definition.multivalued if definition else False,
            "stored": bool(metadata and metadata.store),
            "deprecated": bool(metadata and metadata.deprecated),
            "type": self._describe_type(properties, capabilities),
            "description": definition.description if definition else "",
            "regex": options.get("validation_regex"),
            "values": list(options["values"]) if "values" in options else None,
            "deprecated_description": metadata.deprecated_description if metadata else "",
        }
        if mapping_summary:
            del result["deprecated"]
        return result

    def _ilm_policy_exists(self):
        try:
            self.datastore.client.ilm.get_lifecycle(name=f"{self.name}_policy")
        except elasticsearch.NotFoundError:
            return False
        else:
            return True

    def _delete_ilm_policy(self):
        try:
            self.datastore.client.ilm.delete_lifecycle(name=f"{self.name}_policy")
        except elasticsearch.ApiError:
            return False
        else:
            return True

    def _create_ilm_policy(self: Self, ilm_config: ILMConfig):
        """Create or update the ILM policy for this collection.

        Builds an ILM policy with hot (rollover), optional warm (forcemerge),
        and optional cold phases. No delete phase — retention is handled by
        the retention cronjob.

        The ``ilm_config`` parameter (global :class:`ILMConfig`) is used **only**
        for the hot phase rollover settings (``rollover_max_age`` and
        ``rollover_max_size``). Warm and cold phase configuration is sourced
        exclusively from ``self.ilm_config`` (the per-index :class:`ILMIndexConfig`).

        :param ilm_config: The global ILMConfig with rollover settings (hot phase only).
        """
        self.with_retries(
            self.datastore.client.ilm.put_lifecycle,
            name=f"{self.name}_policy",
            policy=ilm_policy(self.ilm_config, ilm_config),
        )
        logger.info("ILM policy %s_policy created/updated", self.name)

    def _create_index_template(self: Self, ilm_config: ILMConfig):
        """Create or update a composable index template for ILM-managed rollover.

        The template matches '{name}-*' and includes the full registered mappings
        so that rollover indices inherit the correct schema.

        :param ilm_config: The global ILMConfig (unused directly but kept for symmetry).
        """
        template = schema.ilm_template_body(
            self.model_class,
            shards=self.shards,
            replicas=self.replicas,
            policy_name=f"{self.name}_policy",
            rollover_alias=self.name,
        )
        if self.datastore.refresh_interval is not None:
            template["settings"]["index"]["refresh_interval"] = self.datastore.refresh_interval

        self.with_retries(
            self.datastore.client.indices.put_index_template,
            name=f"{self.name}_template",
            index_patterns=[f"{self.name}-*"],
            template=template,
        )
        logger.info("Index template %s_template created/updated", self.name)

    def _get_index_settings(self) -> dict[str, Any]:
        settings = schema.index_settings(self.model_class, shards=self.shards, replicas=self.replicas)
        if self.datastore.refresh_interval is not None:
            settings["index"]["refresh_interval"] = self.datastore.refresh_interval
        return settings

    def _get_index_mappings(self) -> dict:
        return schema.document_mapping(self.model_class)

    def _check_fields(self: Self, indexes: list[str] | None = None):
        if not self.validate or self.model_class is None:
            return

        # A detached historical backer is just as important as the active write index.
        if indexes is None:
            indexes = self.index_list_full
        expected_mapping = schema.document_mapping(self.model_class)
        mapping_data = response_body(
            self.with_retries(self.datastore.client.indices.get_mapping, index=indexes, ignore_unavailable=True)
        )
        if set(indexes) != mapping_data.keys():
            raise HowlerRuntimeError(f"Mapping response for {self.name} did not cover the expected indexes: {indexes}")
        self._check_dynamic_templates(
            expected_mapping["dynamic_templates"] or [], self._live_dynamic_templates(mapping_data)
        )
        flattened = {
            index: self._flatten_mapping_properties(data["mappings"].get("properties", {}), include_objects=True)
            for index, data in mapping_data.items()
        }
        # Compare what discovery would see *after* repair, including materialized dynamic keys
        # and options outside the Howler-managed schema. Only declared fields can be added.
        properties = expected_mapping["properties"]
        for path in set(properties).union(*flattened.values()):
            self._reconciled_property(path, flattened, addition=properties.get(path))

        # Materialize the complete plan before the first put_mapping or settings change.
        additions = {
            index: self._missing_index_fields(index, data["mappings"], flattened[index], expected_mapping)
            for index, data in mapping_data.items()
        }
        self._add_fields(additions)

    def _missing_index_fields(
        self, index: str, mapping: dict[str, Any], live: dict[str, Any], expected: dict[str, Any]
    ) -> dict[str, Any]:
        """Validate one physical mapping and return only its safe explicit additions."""
        if str(mapping.get("dynamic", True)).lower() != str(expected["dynamic"]).lower():
            raise HowlerRuntimeError(f"Index {index} has incompatible root dynamic mapping behavior")
        capabilities = self._live_field_capabilities(index)
        missing: dict[str, Any] = {}
        for path, body in expected["properties"].items():
            if path in live:
                self._check_schema_field(
                    f"{index}:{path}", body, live[path], self._reconciled_capability(path, capabilities)
                )
            else:
                missing[path] = body
            parent = path.rpartition(".")[0]
            while parent:
                ancestor = live.get(parent, {})
                if ancestor.get("type", "object") != "object" or not ancestor.get("enabled", True):
                    raise HowlerRuntimeError(f"Field {index}:{path} has incompatible parent {parent}")
                parent = parent.rpartition(".")[0]
        return missing

    def _live_dynamic_templates(self, data: dict[str, Any] | None = None) -> dict[str, list[dict[str, Any]]]:
        """Return each backing index's dynamic templates in Elasticsearch precedence order."""
        if data is None:
            data = response_body(self.with_retries(self.datastore.client.indices.get_mapping, index=self.name))
        return {
            index_name: list(index_data.get("mappings", {}).get("dynamic_templates", []))
            for index_name, index_data in data.items()
        }

    def _check_dynamic_templates(
        self,
        expected_templates: list[dict[str, Any]] | None = None,
        live_templates_by_index: dict[str, list[dict[str, Any]]] | None = None,
    ) -> None:
        """Refuse missing, changed, or reordered templates while tolerating extra live templates.

        Adding or changing a dynamic template after documents already exist can silently change
        how *future* dynamic keys are typed without touching already-indexed data, so any expected
        template that is missing from a backing index, has changed, or is out of order is refused
        explicitly rather than "fixed" automatically. Extra templates left by a disabled plugin are
        retained with a warning.
        """
        if expected_templates is None:
            expected_templates = schema.document_mapping(self.model_class)["dynamic_templates"]
        expected_templates = expected_templates or []
        expected_order = [next(iter(template)) for template in expected_templates]
        expected_by_key = {next(iter(template)): template[next(iter(template))] for template in expected_templates}

        unsafe: set[str] = set()
        extra: set[str] = set()
        reordered_indices: list[str] = []
        if live_templates_by_index is None:
            live_templates_by_index = self._live_dynamic_templates()
        if not live_templates_by_index:
            unsafe.update(expected_by_key)

        for index_name in sorted(live_templates_by_index):
            templates = live_templates_by_index[index_name]
            live_order = [next(iter(template)) for template in templates]
            live_by_key = {next(iter(template)): template[next(iter(template))] for template in templates}
            unsafe.update(
                key
                for key, expected in expected_by_key.items()
                if key not in live_by_key or live_by_key[key] != expected
            )
            if [key for key in live_order if key in expected_by_key] != expected_order:
                reordered_indices.append(index_name)
            extra.update(live_by_key.keys() - expected_by_key.keys())

        if unsafe or reordered_indices:
            details: list[str] = sorted(unsafe)
            if reordered_indices:
                details.append(f"order differs on {sorted(reordered_indices)}")
            raise HowlerValueError(
                f"Refusing to add or change dynamic mapping templates automatically for collection "
                f"{self.name}: {details}. Dynamic template changes require an explicit "
                "index/template migration."
            )

        if extra:
            logger.warning(
                "Collection %s retains dynamic templates not used by the active schema: %s",
                self.name,
                sorted(extra),
            )

    def _check_schema_field(
        self,
        path: str,
        expected: dict[str, Any],
        live: dict[str, Any],
        capability: dict[str, Any] | None,
    ) -> None:
        """Raise when an existing live field is incompatible with the generated schema."""
        expected_type = cast(str, expected.get("type"))
        live_type = cast(str, live.get("type"))
        if expected_type != live_type:
            raise HowlerRuntimeError(
                f"Field {path} didn't have the expected store type. [{live_type} != {expected_type}]"
            )

        expected_indexed = expected.get("index", expected.get("enabled", True))
        live_indexed = live.get("index", live.get("enabled", True))
        if expected_indexed != live_indexed:
            raise HowlerRuntimeError(f"Field {path} has incompatible indexing. [{live_indexed} != {expected_indexed}]")

        expected_options = normalized_field_mapping(expected)
        live_options = normalized_field_mapping(live)
        for option in (
            "analyzer",
            "normalizer",
            "format",
            "ignore_above",
            "copy_to",
            "enabled",
            "doc_values",
            "store",
            "norms",
        ):
            expected_value = expected_options.get(option)
            live_value = live_options.get(option)
            if expected_value != live_value:
                raise HowlerRuntimeError(
                    f"Field {path} has incompatible {option}. [{live_value!r} != {expected_value!r}]"
                )
        if capability and (
            capability.get("type") != expected_type or capability.get("searchable", live_indexed) != expected_indexed
        ):
            raise HowlerRuntimeError(f"Field {path} has incompatible live field capabilities: {capability}")

    def _ensure_collection(self):
        """This function should test if the collection that you are trying to access does indeed exist
        and should create it if it does not.

        When ILM is configured for this collection, it sets up the ILM policy,
        composable index template, and bootstraps a rollover alias instead of
        using the legacy _hot index naming.

        :return:
        """
        if self.ilm_config:
            return self._ensure_collection_ilm()

        # Create HOT index
        if not self.with_retries(self.datastore.client.indices.exists, index=self.name):
            logger.debug("Index %s does not exist. Creating it now...", self.name.upper())
            try:
                self.with_retries(
                    self.datastore.client.indices.create,
                    index=self.index_name,
                    mappings=self._get_index_mappings(),
                    settings=self._get_index_settings(),
                    aliases={self.name: {}},
                )
            except elasticsearch.exceptions.RequestError as e:
                if "resource_already_exists_exception" not in str(e):
                    raise
                logger.warning("Tried to create an index template that already exists: %s", self.name.upper())

            # Index creation can acknowledge before its primary shard starts on a loaded cluster.
            self._wait_for_status(self.index_name)
        elif not self.with_retries(
            self.datastore.client.indices.exists, index=self.index_name
        ) and not self.with_retries(self.datastore.client.indices.exists_alias, name=self.name):
            # Turn on write block
            self.with_retries(self.datastore.client.indices.put_settings, settings=write_block_settings)

            # Create a copy on the result index
            self._safe_index_copy(self.datastore.client.indices.clone, self.name, self.index_name)

            # Make the hot index the new clone
            self.with_retries(
                self.datastore.client.indices.update_aliases,
                actions=[
                    {"add": {"index": self.index_name, "alias": self.name}},
                    {"remove_index": {"index": self.name}},
                ],
            )

            self.with_retries(self.datastore.client.indices.put_settings, settings=write_unblock_settings)

        self._check_fields()

    def _ensure_collection_ilm(self):
        """Bootstrap an ILM-managed collection with rollover alias.

        Reconcile every existing generation, or migrate a legacy _hot index.
        On a fresh install, create {name}-000001 with its write alias atomically.
        """
        from howler.config_models import config as _config

        ilm_global = _config.datastore.ilm

        ilm_initial_index = f"{self.name}-000001"
        legacy_hot = f"{self.name}_hot"
        existing = self._get_ilm_index_names()
        migrate_hot = not existing and self.with_retries(self.datastore.client.indices.exists, index=legacy_hot)
        alias_actions = self._ilm_alias_actions(existing or [ilm_initial_index])
        if existing or migrate_hot:
            self._check_fields(existing or [legacy_hot])
        self._create_ilm_policy(ilm_global)

        if existing:
            if alias_actions:
                self.with_retries(self.datastore.client.indices.update_aliases, actions=alias_actions)
            self._index_list = existing
            self.index_name = existing[-1]
            logger.debug("ILM collection %s already bootstrapped", self.name.upper())
        elif migrate_hot:
            # Legacy _hot index exists — migrate to ILM
            logger.info("Migrating %s from legacy _hot index to ILM-managed rollover", self.name.upper())

            # Block writes on the old index
            self.with_retries(
                self.datastore.client.indices.put_settings,
                index=legacy_hot,
                settings=write_block_settings,
            )

            # Everything after write-block must be wrapped in try/except to ensure
            # we unblock writes if migration fails — otherwise ingestion is stuck.
            try:
                # Clone the _hot index to the new ILM initial index
                self._safe_index_copy(self.datastore.client.indices.clone, legacy_hot, ilm_initial_index)

                # Apply ILM settings to the new index
                self.with_retries(
                    self.datastore.client.indices.put_settings,
                    index=ilm_initial_index,
                    settings={
                        "index.lifecycle.name": f"{self.name}_policy",
                        "index.lifecycle.rollover_alias": self.name,
                        "index.blocks.write": None,
                    },
                )

                # Swap alias: remove old _hot, add new ILM index as write index
                self.with_retries(self.datastore.client.indices.update_aliases, actions=alias_actions)

            except Exception:
                # Migration failed — rollback to restore ingestion to the old index
                logger.exception(
                    "Migration of %s to ILM failed. Rolling back write-block on %s.",
                    self.name.upper(),
                    legacy_hot,
                )

                # Unblock writes on the old index so ingestion can resume
                try:
                    self.with_retries(
                        self.datastore.client.indices.put_settings,
                        index=legacy_hot,
                        settings=write_unblock_settings,
                    )
                    logger.info("Rollback successful: writes restored to %s", legacy_hot)
                except Exception as rollback_err:
                    logger.critical(
                        "CRITICAL: Rollback failed for %s — index may be write-blocked! Error: %s",
                        legacy_hot,
                        str(rollback_err),
                    )

                # Clean up partially-created ILM index if it exists
                try:
                    if self.with_retries(self.datastore.client.indices.exists, index=ilm_initial_index):
                        self.with_retries(self.datastore.client.indices.delete, index=ilm_initial_index)
                        logger.info("Cleaned up partial ILM index %s", ilm_initial_index)
                except Exception:
                    logger.warning(
                        "Could not clean up partial ILM index %s — manual cleanup may be needed",
                        ilm_initial_index,
                    )

                # Re-raise the original exception so startup fails clearly
                raise

            # Unblock writes on the old index (it stays around until manually removed)
            self.with_retries(
                self.datastore.client.indices.put_settings,
                index=legacy_hot,
                settings=write_unblock_settings,
            )

            # Update index_name to point to the ILM initial index
            self.index_name = ilm_initial_index

            logger.info("Migration of %s to ILM complete", self.name.upper())
        else:
            # Fresh install — create the initial ILM index with alias
            logger.debug("Creating ILM-managed index %s...", ilm_initial_index)
            settings = self._get_index_settings()
            settings["index"]["lifecycle.name"] = f"{self.name}_policy"
            settings["index"]["lifecycle.rollover_alias"] = self.name

            try:
                self.with_retries(
                    self.datastore.client.indices.create,
                    index=ilm_initial_index,
                    mappings=self._get_index_mappings(),
                    settings=settings,
                    aliases={self.name: {"is_write_index": True}},
                )
            except elasticsearch.exceptions.RequestError as e:
                if "resource_already_exists_exception" not in str(e):
                    raise
                logger.warning("ILM index already exists: %s", ilm_initial_index)

            # As on the legacy path, wait for the primary before serving requests.
            self._wait_for_status(ilm_initial_index)

            # Update index_name to point to the ILM initial index
            self.index_name = ilm_initial_index

            self._check_fields([ilm_initial_index])
        self._create_index_template(ilm_global)

    def _ilm_alias_actions(self, generations: list[str]) -> list[dict[str, Any]]:
        """Plan one atomic alias update: every generation is a member, the newest is the write index."""
        try:
            aliases = response_body(self.with_retries(self.datastore.client.indices.get_alias, name=self.name))
        except elasticsearch.NotFoundError:
            aliases = {}
        members = {index: data["aliases"][self.name] for index, data in aliases.items()}

        legacy = f"{self.name}_hot"
        actions: list[dict[str, Any]] = []
        if legacy in members:
            actions.append({"remove": {"index": legacy, "alias": self.name}})
        for index in generations:
            write = index == generations[-1]
            if index not in members or members[index].get("is_write_index", False) != write:
                actions.append({"add": {"index": index, "alias": self.name, "is_write_index": write}})
        return actions

    def _add_fields(self, additions: dict[str, dict[str, Any]]) -> None:
        """Apply prevalidated additions only to the physical indexes that lack them."""
        template_additions: dict[str, Any] = {}
        for index, properties in additions.items():
            if not properties:
                continue
            try:
                self.with_retries(self.datastore.client.indices.put_mapping, index=index, properties=properties)
            except elasticsearch.BadRequestError as err:
                match = re.match(r"Limit of total fields \[(\d+)\]", error_message(err))
                if not match:
                    raise
                new_limit = int(match[1]) + 500
                logger.warning("Increasing the field limit on %s to %s", index, new_limit)
                self.with_retries(
                    self.datastore.client.indices.put_settings,
                    index=index,
                    settings={"index.mapping.total_fields.limit": new_limit},
                )
                self.with_retries(self.datastore.client.indices.put_mapping, index=index, properties=properties)
            template_additions.update(properties)

        if not template_additions:
            return
        if self.with_retries(self.datastore.client.indices.exists_template, name=self.name):
            current_template = self.with_retries(self.datastore.client.indices.get_template, name=self.name)[self.name]
            self.with_retries(
                self.datastore.client.indices.put_template,
                name=self.name,
                **recursive_update(current_template, {"mappings": {"properties": template_additions}}),
            )

    def wipe(self):
        """This function should completely delete the collection

        NEVER USE THIS!

        :return:
        """
        logger.debug(f"Wipe operation started for collection: {self.name.upper()}")

        for index in self.index_list:
            if self.with_retries(self.datastore.client.indices.exists, index=index):
                self.with_retries(self.datastore.client.indices.delete, index=index)

        if self.with_retries(self.datastore.client.indices.exists_template, name=self.name):
            self.with_retries(self.datastore.client.indices.delete_template, name=self.name)

        self._ensure_collection()
