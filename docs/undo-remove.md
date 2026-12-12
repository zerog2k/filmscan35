# Plan: undo for capture removal

Status: **plan for review** - not implemented.

## 1. Problem

Pressing Delete/Backspace with a capture selected removes it permanently.
`CaptureQueue.remove()` unlinks the PNG and the thumbnail immediately and
persists the new index, so there is nothing left to undo. (The capture that
was already lost cannot be recovered by this feature; it is gone unless a
backup exists. This plan prevents the next one.)

## 2. Current behavior (audit)

- `filmscan/session.py`
  - `CaptureQueue.remove(index)` (line ~329): pops the `Capture`, unlinks
    `capture.path` and `capture.thumb_path`, then `save()`.
  - `CaptureQueue.save()` atomically rewrites `index.json`.
  - `_reconcile_next_id()` scans `images/` for `capture_(\d+)\.png` and
    advances the id counter, so ids are never reused in a session.
  - `Capture` loads its image lazily from `path` and caches it (`_image`),
    with an LRU of 8 full frames.
- `filmscan/ui/filmstrip.py`
  - `remove_selected()` (line ~203) calls `queue.remove(index)`, refreshes the
    list, re-selects the neighbour and emits the selection.
  - Delete/Backspace shortcuts are scoped to the list
    (`WidgetWithChildrenShortcut`, line ~107-120).
  - The context menu (`_prepare_menu`, line ~290) offers Remove / Clear / Save.
  - Footer buttons: Remove, Undo, Clear, Save one, Save all.
  - `clear()` deletes everything and says "This cannot be undone."
- `CaptureQueue` is single-threaded on the GUI thread; no locking needed.

## 3. Goals / non-goals

**Goals**

1. A Delete/Backspace removal can be undone from the filmstrip, with a
   button, a `Cmd+Z`/`Ctrl+Z` shortcut and a context-menu entry.
2. The restored capture keeps its image, thumbnail, metadata, mode and queue
   position.
3. Multiple removals can be undone in LIFO order during the session.
4. The undo history is bounded and its disk footprint is cleaned up.

**Non-goals (v1)**

- Undo of *Clear all* (kept destructive, wording stays explicit).
- Redo.
- Undo across application restarts (a persistent trash index is a possible
  follow-up; see §8).
- Undo of edits to the capture (there are none yet).

## 4. Design

### 4.1 Trash instead of unlink

`CaptureQueue` gains a non-destructive detach/restore pair. Removed files are
*moved* to a per-queue `trash/` directory instead of being unlinked:

```
captures/
  images/capture_0007.png
  images/capture_0007_thumb.jpg
  index.json
  trash/
    0007/capture_0007.png
    0007/capture_0007_thumb.jpg
```

`trash/` deliberately sits outside `images/`, so `_reconcile_next_id()` and
`_entry_path()` never see it.

```python
@dataclass
class RemovedCapture:
    capture: Capture       # metadata, mode, label, original paths
    index: int             # queue position at removal time
    trash_dir: Path        # trash/<id>[-N]

class CaptureQueue:
    def detach(self, index: int) -> RemovedCapture: ...
    def restore(self, removed: RemovedCapture) -> Capture: ...
```

- `detach`: pop the capture, drop it from the full-image LRU
  (`self._recent.remove(capture)`) and release its cached frame
  (`capture._image = None`; the files are on disk and restore reloads
  lazily), create `trash/<id>/` (with a `-N` suffix if a stale directory
  already uses that id), move both files there, `save()`, return the record.
- `restore`: move the files back to their original names (the id is still
  free because `next_id` never goes backwards), re-insert at
  `max(0, min(record.index, len(captures)))`, `save()`, return the capture.
- `remove()` stays as the destructive path for the CLI (`queue remove`) and
  for tests.
- `detach` is transactional: if a move fails, move back whatever moved,
  re-insert the capture at its original index (so the next `save()` cannot
  persist the loss), then log and re-raise.

### 4.2 Undo stack in the filmstrip

`Filmstrip` owns the stack (session-only, GUI thread):

```python
self._undo: list[RemovedCapture] = []
MAX_UNDO = 10
```

- `remove_selected()` captures the removed row number *before* re-selecting
  a neighbour (the current code rebinds `index` and reports the wrong row),
  calls `queue.detach()` instead of `remove()`, pushes the record, and
  updates the UI.
- `undo_remove()` pops the record, resets `_last_emitted`, calls
  `queue.restore()`, refreshes, selects the restored index and emits it.
- When the stack exceeds `MAX_UNDO`, the oldest trash directory is deleted.
- `clear()` empties the stack; `CaptureQueue.clear()` also removes the trash.
- Status messages use the row number captured up front:
  `removed capture 7 - Undo available` and `restored capture 7`.

### 4.3 UI

- Footer: an **Undo** button next to Remove, disabled when the stack is
  empty. Tooltip: "Restore the last removed capture (Cmd+Z)".
- Shortcut: `QKeySequence.StandardKey.Undo` scoped to the list
  (`WidgetWithChildrenShortcut`), so a text field elsewhere keeps its own
  undo. This matches the existing Delete scoping.
- Context menu: "Undo remove" above "Remove capture", enabled only when the
  stack is non-empty.
- Re-selection: restore selects the capture's index (clamped), so the user
  sees what came back.
- `_update_buttons()` also enables/disables the Undo action.

### 4.4 Cleanup

- `CaptureQueue.load()` sweeps `trash/` entries older than 24 hours, so both
  the CLI and the UI clean up (a crashed session must not leak forever, and a
  running second instance must not have its undo pulled from under it).
- `CaptureQueue.clear()` removes `trash/` too: it resets the id counter, so
  stale trash from the old numbering must not survive to collide with a
  reissued id.
- On normal app close the trash is not purged (undo history is session-only
  anyway); the age-based cleanup handles it next time.
- The 24 h rule means a removed capture could be recoverable from disk for a
  while even after the undo stack is gone - a small bonus, not a promise.

## 5. Edge cases

| Case | Behavior |
|---|---|
| Undo immediately after delete | Restores at the original index and selects it |
| New captures added after the delete | Index is clamped; LIFO order keeps it sane |
| Remove, then Clear | Clear empties the stack and trash; nothing resurrects |
| Remove several, undo several | LIFO, each restored independently |
| App restart | Stack is gone; stale trash is cleaned after 24 h |
| File missing from trash | Report an error, drop the record, refresh |
| Crash mid-detach | Worst case the index entry is re-read as missing and the files sit in trash until the 24 h sweep; the queue stays consistent |
| Save dialog open | The dialog re-plans from the queue when it runs; undo just refreshes the strip |
| Same queue used by CLI + UI | `trash/<id>/` names are unique; no index entries point into trash |
| Undo while preview is running | Allowed: no scanner interaction, pure queue/UI |

## 6. Tests

`tests/test_session.py`

- `detach` removes the entry from the index but keeps both files in trash,
  clears `_image` and drops the capture from `_recent`.
- `restore` puts the files back, re-inserts at the original index, reloads
  the image lazily and keeps metadata/mode across a reload.
- Restore after later removals clamps the index at both ends.
- A failed move re-inserts the entry at its original index and raises.
- Old-format entries with `thumb_path is None` detach/restore cleanly.
- detach -> reload -> add does not reissue the trashed id.
- `clear()` removes the trash; `remove()` stays destructive.

`tests/test_ui_filmstrip.py`

- Delete then Undo restores the row, the count and the selection.
- Undo is disabled with an empty stack and enabled after a removal.
- `Cmd+Z` scoped to the list triggers undo; the shortcut does not fire when
  the stack is empty.
- Context-menu action enablement includes the new Undo action (the existing
  test hard-codes the action list, so it must be updated).
- Missing trash file: error status, record dropped, strip refreshed.
- Stack cap: 11 removals keep only 10 trash dirs.
- Clear resets the stack.
- Undo after a restart is not offered (fresh Filmstrip, old trash ignored).

## 7. Tasks (for the implementation subagent)

1. `session.py`: `RemovedCapture`, `detach`, `restore`, trash helpers, tests.
2. `filmstrip.py`: undo stack, button, shortcut, context menu, status and
   selection handling, tests.
3. Docs: `docs/architecture.md` (persistence section mentions trash), user
   README bullet, `docs/ui-parity.md` row.
4. Full suite green, then commit.

## 8. Possible follow-up

A persistent trash index (`trash/index.json` with the removed entries and
their metadata) would let a user restore a capture after restarting, which is
closer to "I accidentally deleted this yesterday". It needs a restore UI and
a retention policy; deferred until the session-level version is in use.
