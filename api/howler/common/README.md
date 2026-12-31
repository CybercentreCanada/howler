# Utility Functions

This README covers the helpers in `howler/common`, the general-purpose helpers in `howler/utils`, and the password helpers in `howler/security/utils.py`.

## howler/common

### classification.py

This file, along with its default configuration file `classification.yml`, provides support for handling classifications in the system (access control). It is fully configurable and the configuration definition is provided in-line in the `classification.yml` file.

The `Classification` object provides the methods to parse, normalize and compare classification strings. Get one with `loader.get_classification()`. Some notable methods:

- `list_all_classification_combinations()`: Returns all possible classification strings that the current `classification.yml` file supports.
- `get_access_control_parts(c12n)`: Splits a classification string into parts to be used in a lucene query.
- `intersect_user_classification(user_c12n_1, user_c12n_2)`: Takes two user classification strings and generates the highest classification that both share in common.
- `is_accessible(user_c12n, c12n)`: Verifies whether a user's maximum classification gives them access to a certain classification.
- `max_classification(c12n_1, c12n_2)`: Returns the highest possible classification by mixing both classifications.
- `min_classification(c12n_1, c12n_2)`: Returns the minimum possible classification by mixing both classifications.

### loader.py

Helpers for components that require external configuration: the classification engine and the datastore.

- `get_classification(yml_config=None)`: Returns the `Classification` object for the given `classification.yml` file, or the default file if none is given. Results are cached, and the default file is reloaded when it changes.
- `datastore(archive_access=True)`: Returns the shared `HowlerDatastore` connection, created on first use.

### logging/

Logging is set up from the `logging` section of the configuration, with console, file and syslog handlers and optional JSON output. `logging/format.py` holds the format strings.

- `init_logging(name, log_level=None)`: Configures the `howler` logger once and returns a child logger named `name`. If `log_level` is not given, the configured level is used.
- `get_logger(name="default")`: Returns a logger named after the module path passed in `name`, usually `__file__`.

### net.py / net_static.py

Validation and host network information. `net_static.py` holds static data used by the validators, such as the known top-level domains.

- Validation:
  - `is_valid_port(port)`
  - `is_valid_domain(domain)`
  - `is_valid_ip(ip)`
  - `is_valid_email(email)`
  - `is_ip_in_network(ip, network)`: `network` is an `IPv4Network`.
- Host information:
  - `get_hostname()`
  - `get_mac_address()`

### random_user.py

- `random_user(digits=2, delimiter="-")`: Generates a random username from an adjective and a noun, followed by `digits` random digits. Use `digits=0` to omit the number.

## howler/utils

### chunk.py

Splits sequences into fixed-size pieces.

- `chunk(items, n)`: Yields successive slices of `items`, each up to `n` long. Each slice keeps the type of `items`.
- `chunked_list(items, n)`: Returns the same slices as a list.

        chunked_list([1, 2, 3, 4, 5, 6, 7, 8], 2): [[1, 2], [3, 4], [5, 6], [7, 8]]

### dict_utils.py

Merges, compares and flattens nested dictionaries.

- `recursive_update(d, u)`: Recursively applies the values of `u` onto `d`, updating `d` in place.
- `get_recursive_delta(d1, d2)`: Returns the keys that were added or changed when going from `d1` to `d2`, with their new values. Removed keys are not reported.
- `flatten(data)` / `unflatten(data)`: `flatten` turns nested dictionaries into a single-level dictionary with dotted keys, and `unflatten` reverses it.

        flatten({"a": {"b": 1}}): {"a.b": 1}

### isotime.py

UTC time and ISO 8601 timestamp helpers.

- `DATEFORMAT`: Canonical Howler UTC timestamp format (`"%Y-%m-%dT%H:%M:%S.%fZ"`).
- `parse_datetime(value)`: Normalizes an ISO string or datetime to UTC, accepting `Z` and offsets. Naive values default to UTC unless `require_timezone=True`.
- `format_datetime(value)`: Formats a `datetime` as a UTC ISO 8601 string ending in `Z`.
- `now_as_iso()`: Returns the current time as an ISO 8601 string ending in `Z`.
- `now_as_datetime()`: Returns the current time as a timezone-aware `datetime`.

### json_utils.py

- `canonical_json(value)`: Compact, sorted ASCII JSON for stable identities. Non-JSON values are converted to strings.
- `content_digest(value)`: SHA-256 hex digest of canonical JSON. Use `howler_hash=True` for hit and event hashes, which require standard JSON spacing and reject non-JSON values.

### str_utils.py

Helpers for safely handling strings.

- `safe_str(s, force_str=False)`: Returns a safe, escaped version of `s`.
- `translate_str(s, min_confidence=0.7)`: Detects the encoding of a `str` or `bytes` value with chardet. Returns a dictionary with the detected `encoding`, the detected `language`, and a `converted` safe string.
- `truncate(data, length=100)`: Returns the safe string for `data`, cut to `length` characters with `...` appended if it was longer.

### uid.py

Generates IDs made only of letters and digits (base62), so a double-click selects the whole ID.

- `get_random_id()`: Returns a random base62-encoded UUID4, about 22 characters long.
- `get_id_from_data(data, prefix=None, length=32)`: Returns a deterministic ID derived from `data`. The first `length` hex characters of its SHA-256 digest are base62-encoded. `length` must be 8, 16, 32 or 64. If `prefix` is given, the result is `prefix_<id>`.

## howler/security

### utils.py

Password helpers.

- `get_password_hash(password)`: Returns the hash of a plaintext password.
- `verify_password(password, pw_hash)`: Checks a plaintext password against a hash.
- `get_random_password(alphabet=None, length=24)`: Generates a random password.
- `check_password_requirements(password, lower=True, upper=True, number=False, special=False, min_length=12)`: Returns whether a password meets the given requirements.
