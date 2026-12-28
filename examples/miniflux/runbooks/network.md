# Network
## The app runs but nothing can reach it
The log says the server is listening, but every check is unreachable. Look at `LISTEN_ADDR`. An address that starts with `127.0.0.1` or `localhost` only accepts connections from inside its own container.
Fix: set `LISTEN_ADDR` to `0.0.0.0:8080`. The checks and the published port use 8080, so keep that port.
