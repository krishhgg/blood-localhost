# Vite fixture

One React page served by the Vite dev server. See the [shared contract](../README.md) for the routes it answers.

- Hot-edit target: `src/hot-edit.jsx`
- Default port: 5173. The server fails if the port is taken, and does not move to another one.
- The routes are middleware in `vite.config.js`, so they run in the dev server process.
