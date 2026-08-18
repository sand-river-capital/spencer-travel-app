# TRIP GO contract fixtures

These payloads are **copied verbatim** from the TRIP GO API contract in
`meridian-platform`:

* `docs/TRIPGO_API_CONTRACT.md` — the generated contract document. Every payload
  in it is produced by running `services/decision_os/contract_examples.py`;
  `services/decision_os/tests/test_contract_doc.py` regenerates the document and
  fails if the committed file differs, and
  `apps/ca-tripgo-api/tests/test_contract_shapes.py` replays every documented
  request through the real service and compares the response byte-for-byte.
* `apps/ca-tripgo-api/app/routers/tripgo.py` — the `operations` handler, for
  `operations.json`.

Nothing here was written by hand and nothing was invented. If a shape looks
wrong, it is wrong in the contract and belongs in a change there.

| File | Contract section | What it is |
|---|---|---|
| `operations.json` | `GET /tripgo/operations` | The five operations. There is no sixth, and `chat` is not one. |
| `find.request.json` / `find.response.json` | §1 | Apply a constraint set to the candidate set. |
| `rank.ranked.request.json` | §2d | The party request — six sliders **per member**. |
| `rank.ranked.json` | §2d | State `ranked`: a top set, its stability, and what would change it. |
| `rank.elicitation_required.json` | §2e | State `elicitation_required`: **no scores at all**, a consequence-framed question instead. |
| `rank.infeasible.json` | §2f | State `infeasible`: the request was understood and nothing satisfies it. |
| `preferences.response.json` | §4 | A recorded `PreferenceSignal`, with its full history for the scope. |

## Why they are here

`TRIP_GO_BASE_URL` in `static/index.html` is empty, so the page builds real
contract request bodies and answers them by replaying these files. **No TRIP GO
endpoint is deployed** — the service README states it plainly (*"the Container
App does not exist, no revision runs, and `TRIPGO_API_URL` is set nowhere"*), and
the contract document's own header says *"NO ENDPOINT IS DEPLOYED"*. Setting
`TRIP_GO_BASE_URL` to an origin sends the same bodies to the real service and is
the only change required.

Because a replay is a recording, **moving a slider does not change the answer**
while the base URL is empty. The page says so where a user can see it, rather
than letting a still ranking read as a computed one.

## Regenerating

These are not generated here. To refresh them, take the payloads from the
contract document at the revision you want and replace the files whole — do not
edit a value in place, because the point of these files is that they are what the
service actually returns.
