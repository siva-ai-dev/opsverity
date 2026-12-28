# Database
## The database is stopped
Miniflux logs "connection refused" or cannot find the host `db`. The db service is not running.
Fix: start the `db` service. The data is on a volume, so nothing is lost.
## The database password is wrong
Miniflux logs "password authentication failed". `DATABASE_URL` does not match the password of the database.
Fix: a person must correct the password. OpsVerity is not allowed to change secrets. Restarting or rolling back does not help.
## Too many database connections
PostgreSQL logs "too many clients already", or requests wait for a free connection.
Fix: lower `DATABASE_MAX_CONNS` if PostgreSQL refuses connections. Raise it if Miniflux itself is waiting for one. 20 is a good normal value.
