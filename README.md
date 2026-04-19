# sandbox-mgr

**sandbox-mgr** is a FastAPI-based API server designed to manage isolated "sandbox" environments.

## Features

- **Disk Management**
  - Create, clone, rename, and delete disks.
  - Monitors disk usage (bytes) and tracks the last accessed time.
  - Interacts with JuiceFS directly via Docker to perform fast, metadata-only disk clones.
- **Rsync Integration**
  - Manages Rsync authentication tokens.
- **Browser Management**
  - Lists active browser tabs (with favicons).
  - Closes active browser tabs to clean up the environment.
