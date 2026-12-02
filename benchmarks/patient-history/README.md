# Patient history lifecycle benchmark

This benchmark uses independently declared expectations for a synthetic manual follow-up. The model is driven by the doctor, nurse, terminal, and patient actions in the scenario. It does not consult the database or reconstruct expected entries from the history endpoints.

## Expected results

| Workflow event | Appointment history | Signed message history |
| --- | --- | --- |
| Patient opens a page with the appointment date below the viewport | No display receipt until the full date enters the foreground viewport and the server accepts the acknowledgement | No reply history receipt merely from loading a page |
| Patient displays the current date or opens the current signed reply and the server accepts the acknowledgement | Current date stays on the current appointment card | Current reply stays in the current reply card |
| Doctor signs a replacement in the same invitation cycle | Show only displayed superseded revisions, newest first, up to five; retain separate signings with the same appointment day, including a machine-readable original signing instant | Show only replies explicitly opened before they left the current reply card; preserve verbatim original question, reply, signer, signing time, and original revision |
| Patient sends another question before the doctor revises the plan | No appointment history change | The current revision retains its replies in the existing assistance log until the next plan revision. An unread reply is excluded from older revisions. A question still awaiting reply keeps its original text and time through plan revisions |
| Patient reopens history or leaves and returns to the current card | Reading history does not change eligibility or modify the current appointment. Closing clears the displayed historical text | Reading history does not change eligibility, mark another reply open, or send a new message |
| Working application restarts against the same database | Patient can open the working invitation to read the same eligible history | Patient can open the working invitation to read the same eligible history |
| Nurse reissues the invitation | Previous cycle receipts disappear. New cycle can learn its own history | Previous cycle receipts disappear. A reply still in the current card can be explicitly opened again under the new invitation |
| Doctor stops and then resumes the same invitation | Both history endpoints are unavailable while stopped. Restoring in the same cycle preserves eligible evidence | Same expectation |
| Terminal reopens an exported backup and the doctor signs a new arrangement | Old invitation cannot be reopened. Newly issued invitation starts empty and learns new history independently | Same expectation |

Entries are graded on identity, inclusion, exclusion, order, and completeness across documented page boundaries. Each assertion has to pass. A phone interaction checks entry labels, content ownership, focus, pending-question continuity, and visible data independently from the endpoint state. These observable signals do not measure whether a patient understood the evidence or would take the intended action.

Use versioned local fixtures only. Cases assume continuously valid synthetic manual plans, explicit signing by the assigned doctor, and an otherwise healthy local connection. No hospital service, public source, model service, or real record is required for these expectations.

## Replay

Run from the repository root in an isolated local development environment. The assessment uses the repository's development requirements and an additional pinned evaluator dependency. It starts temporary local services and creates temporary synthetic databases.

```sh
python -m pip install -r requirements-v2-dev.txt 'hypothesis==6.170.27'
python -m playwright install chromium webkit
PYTHONPATH=tests_v2 python -m pytest benchmarks/patient-history/test_lifecycle.py --hypothesis-show-statistics
PYTHONPATH=tests_v2 python -m pytest -rx benchmarks/patient-history/test_phone.py benchmarks/patient-history/test_delayed_receipt.py
CONTINUCARE_V2_BROWSER_ENGINE=webkit PYTHONPATH=tests_v2 python -m pytest -rx benchmarks/patient-history/test_phone.py benchmarks/patient-history/test_delayed_receipt.py
```

The generator is fixed to seed `20261203`, 24 generated plus five explicit examples, no saved Hypothesis example database, and three to nine revisions per example. Each generated revision can include up to three signed messages, differently opened or left unread, a date display or a load without acknowledgement, and a pending question. The explicit examples cover both history page limits, repeated dates, mixed read and unread messages, repeated access, application restart, same-invitation resume, and reopening an exported backup. The generated set exercised 11 reissues, 10 application restarts, two backup recoveries, and one stop and resume. The main phone case uses the real patient, nurse, and doctor screens and opens a working database from two successive processes. The two rapid-signing cases separately fix their clock to the same minute and the same second. Their patient-visible rows each include the original plan revision and the Shanghai signing time to seconds.

The date boundary check models a successfully acknowledged viewport exposure at the HTTP level, and the phone cases check actual viewport/click behavior. The tests use a healthy manual follow-up except where the delayed-receipt characterization explicitly changes request order. The appointment and message history files from the existing suite separately cover representative local hospital projections. The generated sample size is a scenario count, with no production traffic distribution or estimate of patient comprehension. There is no physical-device, real hospital, or accessibility-user study result.

## Delayed acknowledgements

The baseline lost a patient history entry when a doctor signed a replacement before the browser's acknowledgement reached the server. The date request returned 409 and the message request returned 404. The originating clinical records stayed available through the clinician's signing register and original submission receipt.

The repaired workflow accepts the original display or open acknowledgement under the same active invitation during five minutes after the first replacement. The browser uses the proof from the original projection, and the service verifies the currently authorized invitation and matching original hospital patient binding. An older client can still acknowledge its current reply without a history proof. That acknowledgement alone does not create a history entry. Repeated accepted requests keep one original record and receipt time.

The phone checks separately hold each acknowledgement in flight across replacement. They check original data and version after receipt, an expired acknowledgement and its guidance, then the manual retry after a short connection failure. The API checks the exact five-minute boundary and one millisecond beyond it, two replacement signings, an application restart, withdrawal and resume, a reissued invitation, and changed hospital authorization. The date and message results are separate cases. A currently unread message stays unread when an older action is confirmed.

Server confirmation timestamps mark receipt by the application. The independent browser tests can establish ordering inside the controlled scenario. Deployment does not infer when the original interaction occurred relative to the replacement. Real phone interaction, accessibility-user tests, and patient comprehension remain outside this local benchmark.
