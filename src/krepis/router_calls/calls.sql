-- The named calls from LiteLLM's spend log as JSON, under the columns of schema.sql: the only place that reads its
-- columns. It stores UTC without a zone. A caller can write any text into the metadata, so a number is read only where
-- there is one: a cast that failed would stop every later run at that call.
SELECT json_agg(call)::text FROM (
    SELECT request_id, "startTime" AT TIME ZONE 'UTC' AS started_at, "endTime" AT TIME ZONE 'UTC' AS ended_at, status,
           call_type,
           -- A call that LiteLLM passed on with a Claude plan's sign-in: it notes that, and names the provider as if the call were
           -- billed to our key. A refusal keeps only the address asked, no provider and no note. LiteLLM prices such a call only
           -- when Anthropic says that it bills extra usage past the plan: that is spend, so it stays among the billed calls.
           -- The caller of a refused call can write its provider too: the two plans' names count only where LiteLLM gave them.
           CASE WHEN passed_on AND spend = 0
                     AND (plan_noted = 'true' OR status = 'failure' AND nullif(custom_llm_provider, '') IS NULL
                                                 AND api_base LIKE '%%/v1/messages%%') THEN 'claude-plan'
                WHEN custom_llm_provider = 'claude-plan' OR custom_llm_provider = 'chatgpt' AND NOT passed_on THEN NULL
                ELSE custom_llm_provider END AS provider, model,
           -- LiteLLM overwrites model_group with the group that answered. A call refused before routing has the group in model.
           CASE WHEN asked IS NOT NULL OR fallbacks > 0 THEN asked
                ELSE coalesce(nullif(model_group, ''), CASE status WHEN 'failure' THEN nullif(model, 'unknown-model') END)
           END AS group_asked,
           nullif(metadata ->> 'user_api_key_alias', '') AS app,
           coalesce(nullif(caller ->> 'callsite_id', ''), (
               SELECT nullif(substr(tag, 10), '') FROM jsonb_array_elements_text(
                   CASE jsonb_typeof(request_tags) WHEN 'array' THEN request_tags ELSE '[]' END) tag
               WHERE tag LIKE 'callsite:%%' LIMIT 1)) AS callsite,
           caller ->> 'trace_id' AS trace_id, caller ->> 'span_id' AS span_id, caller ->> 'run_id' AS run_id,
           CASE WHEN jsonb_typeof(caller -> 'scan_seconds') = 'number'
                THEN CASE WHEN (caller ->> 'scan_seconds')::numeric = 0
                            OR abs((caller ->> 'scan_seconds')::numeric) BETWEEN 5e-324 AND 1.7976931348623157e308
                          THEN (caller ->> 'scan_seconds')::double precision END
           END AS scan_seconds,
           CASE WHEN jsonb_typeof(caller -> 'scan_failed') = 'boolean'
                THEN (caller ->> 'scan_failed')::boolean END AS scan_failed,
           fallbacks,
           spend AS spend_usd, prompt_tokens AS input_tokens, completion_tokens AS output_tokens, total_tokens,
           coalesce(substring(openai_cached FROM '^\d{1,18}$'), substring(anthropic_cached FROM '^\d{1,18}$')) AS cached_tokens,
           cache_hit
    FROM "LiteLLM_SpendLogs"
    CROSS JOIN LATERAL (
        SELECT metadata -> 'spend_logs_metadata' AS caller, nullif(metadata ->> 'original_model_group', '') AS asked,
               substring(metadata ->> 'attempted_fallbacks' FROM '^\d{1,9}$')::integer AS fallbacks,
               metadata #>> '{usage_object,prompt_tokens_details,cached_tokens}' AS openai_cached,
               metadata #>> '{usage_object,cache_read_input_tokens}' AS anthropic_cached,
               metadata ->> 'used_client_oauth_token' AS plan_noted) read
    -- A caller can write call_type into a call that is refused, but on every route of its own LiteLLM notes `false`.
    CROSS JOIN LATERAL (
        SELECT call_type = 'pass_through_endpoint' AND plan_noted IS DISTINCT FROM 'false' AS passed_on) way
    WHERE request_id = ANY(%(ids)s)
) call
