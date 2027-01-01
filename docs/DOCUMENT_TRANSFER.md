# Moving a document to a connected instance

A user moves a document to an instance they paired with
([FEDERATION_PAIRING.md](FEDERATION_PAIRING.md)): Knowledge -> Move -> Connected instance.
The invoice triage uses the same path for private invoices ([EMAIL_INGEST.md](EMAIL_INGEST.md)).

## What happens

1. The file goes to the other instance, into the inbox of the user who paired there.
2. That instance builds its own text, facts, graph and Paperless entry from it. Nothing derived is copied.
3. Once it has signed that all of this is finished, the document is deleted here: chunks, facts, graph
   edges, entities nothing else knows, contact points, mail log, Simba proposal, the Paperless entry
   (trash included).

"Finished" means complete: if the model server fails while facts or graph are built, the receiver runs
the step again, up to five times, and then reports `incomplete`; moving the document again starts over.

Nothing is deleted before step 3. If the other instance is not reachable, the move is retried every
30 seconds. If it refuses or fails, the document stays and the row says why.

## Switching it on

The RECEIVING instance needs `FEDERATION_DOCUMENT_RECEIVE_ENABLED=true` (default off: 404).
`FEDERATION_DOCUMENT_KB_NAME` (`Eingang`) and `FEDERATION_DOCUMENT_TO_PAPERLESS` (`true`) say where it goes.
Sending needs no switch, only a version with this feature on both sides.

## Rules

- Only the document's owner can move it, and only over a pairing of their own.
  The same holds for an attachment held by the invoice triage: admins see it but cannot send it.
- The list the move was started from shows how far it got, when the other side was last asked, and why it came back.
- `https://` only. A pinned certificate is checked on the connection that carries the file.
- The signed envelope names sender, recipient, size and hash; it is checked before the file is read.
- An instance answers about a document only to the peer that delivered it.
- A graph edge that another document or chat states too stays, without its reference to the document.
- A multi-page PDF is not split again at the receiver.
- Mail and folder import do not bring a moved document back; uploading it by hand does.
- If both sides move the same file to each other, one copy stays.
- `FEDERATION_DOCUMENT_RATE_PER_MINUTE` (`120`) limits the calls per sender; over it, the sender waits.
- A Paperless entry that was there before the document, or that something else refers to, is kept.

## Not covered

Database backups keep the document until they expire. Chat messages and memories that mention it stay.
A document already uploaded to Simba stays there.
