# SLICES MRS plugin

`SlicesMRSPlugin` publishes curated files to a configured SLICES MRS instance
and stages metadata for downstream consumers. HTTP publication requires MRS
endpoint settings and either `MRS_CLIENT_SECRET` (or
`MRS_CLIENT_SECRET_FILE`) or username/password credentials. Installing the
plugin without either MRS configuration or `AWS_ENDPOINT` fails startup.

## Shared metadata staging

```python
receipt = cls.plugins["SlicesMRS"].stage_metadata(
    metadata, object_name="sine-dataset.json",  # bucket defaults to mrsmetadata
)
# {"bucket": "mrsmetadata", "object_name": "sine-dataset.json"}
```

Staging replaces that JSON object in S3-compatible storage. It does not publish
a dataset to MRS. Configure `AWS_ENDPOINT`, `AWS_DEFAULT_REGION` (default
`eu-central-1`), `AWS_ACCESS_KEY_ID`, and `AWS_SECRET_ACCESS_KEY`. Both credentials
support the framework's `_FILE` companion; set only one form per credential.
Provision the destination bucket before calling. The plugin uses path-style S3,
fixed timeouts, and at most three attempts; it closes the client after each call.

S3 configuration is checked only when staging is used, and staging requires no
OAuth configuration. Existing HTTP publication still uses MRS credentials and
does not require S3 configuration. Staging raises a sanitized `RuntimeError` on
failure, updates `last_error()`, and records `mrs.stage_metadata` observations.
