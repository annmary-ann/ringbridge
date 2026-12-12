# ringbridge-connector-jsonfile

An example third-party connector for [Ringbridge](https://github.com/annmary-ann/ringbridge),
written against the connector SDK ([authoring guide](../../../docs/connectors/authoring.md)).

- `crm`: contacts and call notes in a JSON file you can open and edit.
- `messaging`: every message is appended to a JSONL file instead of being sent. Useful as a
  dry run before connecting a real SMS or email provider.

```yaml
connectors:
  crm: { provider: jsonfile, options: { path: data/contacts.json } }
  messaging: { provider: jsonfile, options: { path: data/outbox.jsonl } }
```

```sh
pip install ./examples/connectors/ringbridge-connector-jsonfile
ringbridge connectors list        # jsonfile shows up next to the built-ins
```

One process at a time: it is meant for demos and very small setups, not a busy line.
