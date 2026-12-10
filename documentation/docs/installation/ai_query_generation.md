# AI query generation

The search bars on the hit search, grid, view, dossier, and action pages can show
an AI button that turns a natural-language request into a Lucene query. If a
query is already in the search bar, it is sent so the model can refine it. The button
is hidden when the search includes indexes other than hits, such as events, because
queries are generated and validated against the hit schema.

## How it works

1. Howler sends the analyst's request to the configured AI model, along with
   every indexed hit field, its type, the allowed values of enumerated fields
   such as `howler.status`, and the analyst's username and email so that
   requests such as "hits assigned to me" can be resolved. Other users'
   details aren't sent.
2. The model replies with the query in a fenced `lucene` code block, followed by
   an explanation of its choices, which is required.
3. Howler validates the query: it must be accepted by Elasticsearch, use only
   known hit fields, and only search values its fields can hold, so that it
   can't silently match no hits. Enumerated fields such as `howler.status` only
   hold their listed values, and emails in `howler.votes.*` must be lowercase,
   as stored. Users aren't checked against the user directory, so searches for
   former users still work. Field patterns in `_exists_` must be quoted, as in
   `_exists_:"howler.*"`, since Elasticsearch matches no field with an unquoted
   one, and `*` is the only wildcard Elasticsearch supports in field names.
   If Elasticsearch can't be reached to validate the query, generation stops
   with an error instead of returning an unvalidated query.
4. If validation fails, the rejected query and its error are sent back to the
   model so it can correct the query, for up to `max_attempts` attempts and
   `timeout_seconds` seconds. Otherwise, the analyst is shown the last problem
   and asked to rephrase the request.
5. The validated query is placed in the search bar. A "Why this query?" button
   shows the model's explanation until the query is edited.

## Configuration

Query generation sends its requests through the same provider call as
[AI triage](ai_triage.md#configuration), so it uses the same `endpoint`, `model`,
credentials, `headers`, and size limits. It is enabled with `lucene.enabled`,
independently of the AI triage action, which stays controlled by
`core.ai.enabled`:

```yaml
core:
  ai:
    enabled: false # the AI triage action, not needed for query generation
    endpoint: https://ai.example.invalid/v1/chat/completions
    model: triage-model # optional when only query generation is enabled and sets its own model
    lucene:
      enabled: true
      model: query-model # optional, defaults to core.ai.model
      instructions: >- # optional, appended to the built-in prompt
        Prefer event.created over timestamp for time ranges.
      timeout_seconds: 60 # absolute time limit to generate a query, across all attempts (1-600)
      max_attempts: 3 # answers the model gets to produce a valid query (1-10)
      max_prompt_chars: 2000 # longest request an analyst can send
      max_error_chars: 1000 # longest validation error sent back to the model
```

Every setting can also be set with nested environment variables, for example
`HWL_CORE__AI__LUCENE__ENABLED=true` or `HWL_CORE__AI__LUCENE__TIMEOUT_SECONDS=30`.

As with AI triage, a configured `api_key` is sent to the provider; otherwise the
analyst's Bearer token is forwarded. The analyst waits while Howler generates
the query, so keep `lucene.timeout_seconds` below the request timeout of any
reverse proxy in front of Howler. When `ui.audit` is enabled, prompts are
recorded in the audit log.
