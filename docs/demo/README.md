# Switchyard walkthrough video

[Watch the Switchyard walkthrough](switchyard-demo.mp4) (26 seconds, 1440x900, captioned, no audio).

The recording uses the real Switchyard 0.10.0 dashboard, Assay 1.10.0 API, and a local
receiver. It shows:

1. A signed `member` webhook whose payload Assay rejects: nothing reaches the receiver
   and the dead letter stores the grouped report.
2. Opening the dead letter to see the path, message, hint, sample and original payload.
3. A valid `member` webhook passing Assay and being delivered.
4. A webhook whose destination is down: retried according to route policy, then
   dead-lettered with the final error and attempt count.
5. Starting the destination again, opening that delivery failure, and using Replay.
   The replay is delivered while the original dead letter stays as history.
6. Using operator lookup to find the event, delivery and dead-letter report by delivery
   id.

The demo route file used two local routes, `members-to-sink` (validated by Assay) and
`delivery-check` (destination on port 9101, initially down), against a scratch SQLite
database. The dashboard updates are the same polling and replay calls used in normal
operation.

To reproduce manually:

```powershell
cd C:\Users\zache\Claude\Projects\Zachery\switchyard
uv sync --extra dev
uv run switchyard serve --config examples/routes.yaml --port 8080
```

Send signed webhooks with `examples/send_webhook.py`; run `examples/receiver.py` as the
destination. The video was generated from the committed static dashboard JavaScript.
