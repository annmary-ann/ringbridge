# Recordings

An agent with `spec.recording.enabled` records every call it answers or makes: both sides mixed
into one Ogg (Opus) file, written to your S3-compatible store, downloadable through links that
expire, and deleted when the project's retention period ends.

```yaml
spec:
  disclosures:
    greeting: "Hello, Smile Dental. This call is answered by an AI assistant and is recorded."
  recording: { enabled: true }
```

## The caller is told first

Recording a call without saying so is illegal in many places and unkind everywhere. When
recording is on, `ringbridge agent validate` fails unless the disclosure greeting says the call
is recorded ("record", or रिकॉर्ड / റെക്കോർഡ് for Hindi and Malayalam greetings). The greeting
is spoken before anything else (ADR-0013). Turning the disclosure off
(`unsafe_disable_disclosure: true`) turns this check off too, with a warning, as for the
greeting itself.

## How it works

1. **Start.** When the worker reports that the call started, the control plane writes a
   `starting` recording and asks [LiveKit Egress](https://docs.livekit.io/home/egress/overview/)
   to record the room (audio only, every participant mixed), uploading to
   `recordings/<project>/<call>.ogg`. The worker never holds storage credentials.
2. **Progress.** LiveKit's `egress_started` and `egress_ended` webhooks move it to `recording`,
   then to `ready` with the file's size and duration, or to `failed` with Egress's error. The
   webhooks arrive at the same `/internal/livekit/webhook` that closes calls.
3. **End.** Egress stops by itself when the room closes at the end of the call.
4. **Retention.** Every `RINGBRIDGE_RECORDING_SWEEP_INTERVAL_S` (an hour), the control plane
   deletes files older than the project's retention period and marks them `deleted`. A
   recording Egress never started is marked `failed` after 10 minutes, so none stays
   `starting` forever.

A recording that couldn't be made says why instead of being missing: Egress not running,
storage refusing the upload, or no store configured (`RINGBRIDGE_S3_ENDPOINT` unset).

## Reading and deleting

```console
$ ringbridge calls recording 1a571277
recording ready
duration 21 s, 343427 bytes
kept until 2027-01-16T06:19:15Z
download (until 2026-12-17T06:34:16Z):
http://localhost:8333/ringbridge-recordings/recordings/.../1a571277-....ogg?X-Amz-...

$ ringbridge calls recording 1a571277 --delete    # now, e.g. when the caller asks
```

- `GET /v1/calls/{id}/recording`: status, size, duration, when it will be deleted, and while
  it's ready a presigned download link valid for `RINGBRIDGE_RECORDING_URL_TTL_S` (15 minutes).
  Anyone with the link can download the file until then, so treat links like passwords.
- `DELETE /v1/calls/{id}/recording`: delete the file now. The recording stays listed as
  `deleted`, so the call shows there was one.

## Retention

```console
$ ringbridge project show
default: recordings kept 30 days (the deployment default)
$ ringbridge project retention 90
$ ringbridge project retention default
```

`PATCH /v1/project` with `{"recording_retention_days": 90}` does the same; `null` goes back to
`RINGBRIDGE_RECORDING_RETENTION_DAYS` (30). A new period applies to existing recordings too:
shortening it deletes the older ones at the next sweep.

## Storage

Any S3-compatible store works (ADR-0015): AWS S3, Cloudflare R2, Backblaze B2, Google Cloud
Storage's interoperability API, MinIO, or SeaweedFS as in the dev stack. The control plane signs
its own requests (Signature Version 4) and creates the bucket if it's missing.

| Variable | Default | Meaning |
|---|---|---|
| `RINGBRIDGE_S3_ENDPOINT` | unset | The store's URL. Unset: recording is off and recordings say so |
| `RINGBRIDGE_S3_BUCKET` | `ringbridge-recordings` | Bucket |
| `RINGBRIDGE_S3_REGION` | `us-east-1` | Region, for signing |
| `RINGBRIDGE_S3_ACCESS_KEY`, `RINGBRIDGE_S3_SECRET_KEY` | | Credentials; give them only this bucket |
| `RINGBRIDGE_S3_PATH_STYLE` | `true` | `host/bucket/key` URLs; `false` for `bucket.host/key` |
| `RINGBRIDGE_S3_EGRESS_ENDPOINT` | the endpoint | Where Egress reaches the store, if elsewhere (in Docker: `http://s3:8333`) |
| `RINGBRIDGE_S3_PUBLIC_ENDPOINT` | the endpoint | Where download links point, if users reach the store elsewhere |
| `RINGBRIDGE_RECORDING_RETENTION_DAYS` | `30` | Default retention, 1 to 3650 days |
| `RINGBRIDGE_RECORDING_URL_TTL_S` | `900` | How long a download link works (at most 7 days) |
| `RINGBRIDGE_RECORDING_SWEEP_INTERVAL_S` | `3600` | How often the retention sweep runs; `0` turns it off |

## In development

Egress is a 4 GB image, so it has its own profile:

```bash
docker compose --profile recording up -d egress
RINGBRIDGE_S3_ENDPOINT=http://localhost:8333 RINGBRIDGE_S3_EGRESS_ENDPOINT=http://s3:8333 uv run poe serve
```

Egress shares LiveKit's network namespace, like the agent worker, because the dev LiveKit
advertises 127.0.0.1 for media. Its headless Chrome is told to allow loopback and to show its
real addresses (`deploy/compose/egress.yaml`); without that, every recording fails with "Start
signal not received". Production LiveKit advertises reachable addresses and needs neither flag.

## Tests

The S3 client is checked against AWS's published Signature Version 4 examples, and then against
SeaweedFS: uploads, presigned downloads, expired and tampered links, and deletes. The recording
lifecycle tests fake Egress but use the real store, including the retention sweep deleting the
file once its period ends. A real Egress run is a manual check, not a CI one (the image is too
big for every run).
