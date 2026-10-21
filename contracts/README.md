# Shared contracts

`admin.openapi.yaml` is OpenAPI 3.1 in the JSON subset of YAML. Python and
Node read the same document without generated models or an additional YAML parser.
Every admin child route includes `orgId`; `x-role-scopes` and descriptions define
current-membership authorization. These declarations do not implement authorization.

Usage events allow only enumerated metadata fields. Costs are nonnegative integer
USD microdollars bounded by JavaScript's safe-integer range. Nullable token/cost
fields mean unknown, not zero. UTC timestamps end in `Z`; `billingMonth` retains
the approval month across settlement. Token categories may overlap and must not
be summed blindly. Runtime constants are the approved production configuration.

Run `make test-contracts` and
`make test-contracts CASE=reject-secret-and-invalid-runtime`. Both validators use
`fixtures/cases.json`, roundtrip each payload, and compare actual acceptance to
the fixture's expected acceptance. Optional `currentRevision` checks strict
revision advancement against existing sink state; JSON Schema alone cannot know
the stored revision. A stale event is ineligible to replace the stored row; the
future consumer must ignore/ack it rather than repeatedly retry it.

`--evidence PATH` selects a task directory; otherwise `E` is the evidence root
and the task directory is `E/task-1`. Python writes its report first; Node checks
matching source hashes and per-fixture verdicts before recording the combined
report. Schema acceptance does not prove runtime model ceilings, current roles,
transaction atomicity, or provider behavior; those require later service tests.

Each invocation first replaces its current receipts with `passed: false` and
`status: incomplete`. Early failure therefore cannot leave an old success current;
the process exit code and captured log identify the failure. Node publishes the
combined success only after source hashes and verdicts match. Run the regression
with `uv run --project backend --frozen python contracts/check_receipts.py --evidence PATH`.
