# Ergo landing safety

- A squash commit has one parent; verify the landed content against the reviewed branch diff rather than expecting a second parent.
- Preserve dirty target checkouts and ask before committing or overwriting existing changes. Commit or push only when explicitly authorized.
