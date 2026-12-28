# Vite fixture

One React page served by the Vite dev server. See the [shared contract](../README.md) for the routes it answers.

- Hot-edit target: `src/hot-edit.jsx`
- Default port: 5173. The server fails if the port is taken, and does not move to another one.
- The routes are middleware in `vite.config.js`, so they run in the dev server process.

## Editing files from a test

Vite 8.4.6's file watcher has two behaviours that can make an edit vanish. Both leave the page on old content until the next change.

- A change to a file within 50 ms of the previous change to it is dropped. Nothing catches up later.
- Saving in place empties the file and then writes it. On a busy machine Vite can read the file while it is empty and serve an empty module. The write that follows usually falls inside the 50 ms, so it is dropped.

The [checker](../verify) therefore saves the way many editors do, by writing a temporary file and renaming it over the original, and waits 250 ms between two saves. Do the same in any test that edits this fixture, or a missing update will look like a fault in the tool under test.
