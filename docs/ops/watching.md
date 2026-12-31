# Watching a server

`deploy.sh` looks at the server once a minute (`--watch`, from cron) and writes to you when
something breaks: one email when it turns bad, with what to do about it and how to sign in,
and one when it is fixed. The look runs
outside the app, so it still works when the app does not.

## Set it up

In `.env`:

```bash
WATCH_EMAIL=you@example.com
WATCH_PING_URL=https://hc-ping.com/your-check
```

- `WATCH_EMAIL` is sent to with the `SMTP_*` settings in `.env`. A new address gets a first mail
  within a minute of the next `./deploy.sh`. If it does not come, look in the spam folder, then
  at the address.
- `WATCH_PING_URL` is for the one thing a server cannot report: that it is gone. Any service
  that expects a call and tells you when it stops will do. Set it to expect a call every
  minute and to wait five. It is called only while everything is well.

Once a day a mail says "All well", or what is not. If it does not come, something is wrong.
`WATCH_DAILY_HOUR` changes the hour (UTC).

## What it looks at

| What | Bad when | Said |
|---|---|---|
| The site | its public address does not answer | after a minute |
| The app, and its database | the app does not answer on the server, or cannot reach the database | after a minute |
| Requests that failed | 5 or more in 15 minutes, and 2 of 100 | after a minute |
| Redis | it does not answer, so request limits are off | after 15 minutes |
| Slow answers | more than 5 of 100 take over a second | after 15 minutes |
| Disk | less than 15% free | after 15 minutes |
| Memory | less than 10% of memory and swap free | after 15 minutes |
| Backup, database files, restore test, and what leaves the server of them | the last good one is over 26 hours old | after a minute |
| The database's log: copied here, and sent outside | nothing for half an hour | after a minute |
| The copy outside, downloaded and started | not proven for over 8 days | after a minute |
| Work nobody sees fail (an email not sent, a count not kept) | three times in 15 minutes | after a minute |

What to do:

| What | Do this on the server |
|---|---|
| The site, the app, its database | after a new release `./deploy.sh --rollback`, otherwise `./deploy.sh` |
| Failed requests | the same; `./deploy.sh exec mayinsa faults` says what failed |
| Redis | `./deploy.sh` |
| Slow answers | often passes; `./deploy.sh exec mayinsa timings` says what is slow |
| Disk | a larger disk, or a smaller `DB_BACKUP_RETENTION` in `.env` |
| Memory | `reboot`; if it comes back, a server with more memory |
| Backups on the server | `./deploy.sh --backup-db`, which shows what stops it |
| Backups outside | `./deploy.sh connect-backups`, which shows what stops it |

A thing is well again only when there is proof: a new backup, requests that succeed. Time
passing proves nothing, and neither does silence. It must also last: three minutes, or thirty
when the same thing was called well within the last hour. What breaks and mends all day is one
mail and stays wrong.

## Look yourself

```bash
./deploy.sh --watch                    # everything above, now
./deploy.sh exec mayinsa faults        # what went wrong in the last day, by kind and place
./deploy.sh exec mayinsa timings       # the slowest routes, with their database queries
./deploy.sh exec mayinsa tool-calls    # how often each tool is used
```

## What is written down

For 14 days, in the server's own database: per hour and route, how many calls, how long they
took, and which kinds of error happened where in the code. Never an address, a message, a
name, or anything somebody saved or searched for. The logs keep to the same rule: an error is
logged by its type and the lines of code it passed through, because databases repeat the text
they failed on. nginx logs the first two parts of an address and nothing after them.
