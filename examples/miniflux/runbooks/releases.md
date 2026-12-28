# Releases
## A new release crashes at startup
The container restarts again and again soon after the image was changed, and the log ends with the same error each time.
Fix: return to the last healthy image. If the log mentions a database migration that already ran, ask a person first, because the old version may not work with the new tables.
