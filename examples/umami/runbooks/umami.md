# Umami
## Nothing can reach the app
The log says Next.js is ready, but every check is unreachable. Compare the port in the log with the `PORT` setting.
Fix: set `PORT` to `3000`, because the checks and the published port use it.
`HOSTNAME` has no effect: the startup script always sets it to `0.0.0.0`.
## Pages load but the data does not
The heartbeat and login page work, but the database check returns 500 and the log says "Can't reach database server". The heartbeat does not use the database.
Fix: start the `db` service if it is stopped. The data is on a volume, so nothing is lost.
## The database refuses the login
The log says "Authentication failed against the database server" (P1000). `DATABASE_URL` has the wrong user or password.
Fix: a person must correct it. OpsVerity is not allowed to change secrets.
## A new version crashes at startup
The container restarts again and again soon after the image was changed.
Fix: return to the last healthy image. If the new version already changed the database tables, ask a person first.
