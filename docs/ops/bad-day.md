# On a bad day

Four things that can go wrong, and what to type. Read this once while nothing is wrong, and
check that you have what the second one needs. Every command is typed on the server: sign in
first with `ssh root@<its address>`.

## A release is broken

```bash
cd /var/www/mayinsa && ./deploy.sh --rollback
```

The previous release takes over again. It is still running for about ten minutes after a
deploy, so going back then takes seconds; later it is started and checked first, which takes
up to a minute. The database stays as it is: schema changes only ever add, so the earlier
release works with them. When a data step has removed something earlier releases need, the
command says so and changes nothing.

`./deploy.sh` deploys the branch again, so fix or revert the commit before the next one.

## The server is gone

You need the five lines you kept on another computer: the four that begin with `CLOUDFLARE_BACKUP_`,
and `BACKUP_KEY`. Without the last one nobody can open the backups, you included.

1. Get a new server with Ubuntu 24.04 and sign in: `ssh root@<its address>`.

2. Get the code. For a private repository, let the server read it first
   ([deploying.md](deploying.md#server-git-clone)).

   ```bash
   mkdir -p /var/www && cd /var/www && git clone <your repository> mayinsa && cd mayinsa
   ```

3. Make a file `.env` with those five lines: `nano .env`, paste them, then Ctrl+O, Enter,
   Ctrl+X. All other settings are in the backup.

4. Bring the database back:

   ```bash
   cd /var/www/mayinsa && ./deploy.sh --restore outside
   ```

   It goes on when your connection drops; `tail -f backups/restore.log` shows how far it is.
   When the bucket holds the backups of more than one database, it lists them and asks for
   `--database <number>`.

5. Point the domain at the new server, then start everything:

   ```bash
   ./deploy.sh
   ```

   Let's Encrypt only gives a certificate to the server the domain points at. If that change
   takes a while to arrive, run the command once more afterwards. With a certificate of your own
   (`TLS_MODE=origin`), put it in place first. When `RELEASE_IMAGE` is set for a private
   registry, `docker login` comes first.

6. Let this server take over the backups. Until then it sends none, because the bucket still
   belongs to the lost one:

   ```bash
   ./deploy.sh connect-backups
   ```

A deploy on a new server never starts with an empty database while the bucket holds backups:
it stops and names the command of step 4.

What was written in the last five minutes or so before the loss may be missing: that is how
often the database's log leaves the server.

## Data was damaged, and the server is fine

Go back to the minute before it happened (UTC):

```bash
cd /var/www/mayinsa && ./deploy.sh --restore backups --until "2027-01-31 14:05"
```

The site is down while this runs. The restored database goes into a new volume and the
damaged one is left as it was, under the name the command prints. To go back to it, set
`DB_VOLUME` in `.env` to that name and run `./deploy.sh`. Remove the old volume once you are
sure: it still holds everything that was in it.

Was it the wrong minute? Run the command again with another one, earlier or later. Nothing of
the first restore gets in the way.

When the restore cannot be done, for example because the log does not reach that minute, the
command says why, puts the database from before back and starts the site again.

Everything written after that minute, by everyone, is gone from the restored database. When
one project was damaged, it is usually better to restore on another machine and move only that
project over with `mayinsa export --project` and `mayinsa import`.

## A secret of the server leaked

Change it in `.env`, then run `./deploy.sh`.

| What leaked | Change | What people notice |
|---|---|---|
| `JWT_SECRET` | a new random value (`openssl rand -hex 32`) | everybody signs in again, connected apps reconnect |
| `API_TOKEN` | a new random value | whatever uses that token needs the new one |
| `DB_PASSWORD` | a new random value; the deploy tells the database | errors for the minute or two until the deploy is done |
| the mail password | a new one from the mail provider, then delete the old one there | nothing |
| the Cloudflare key | see below | nothing |
| `BACKUP_KEY` | see below | nothing |
| the whole `.env`, or the server itself | all of the above, on a new server | as above |

Afterwards `./deploy.sh --watch` says that everything is well, and signing in still works.

**The Cloudflare key.** In Cloudflare, under R2, make a new key for the bucket and delete the
leaked one. Put the new pair into `.env` and into your copy on the other computer, then run
`./deploy.sh connect-backups`. The backups stay closed without `BACKUP_KEY`.

**`BACKUP_KEY`.** Whoever has it and the files can open the backups, so both change:

1. Empty the line `BACKUP_KEY=` in `.env`, then run `./deploy.sh connect-backups`. It makes a new
   key and sends a first copy.
2. Replace the line in your copy on the other computer: `grep BACKUP_KEY .env` shows it.
3. In Cloudflare, delete the older files in the bucket (all but today's). A lock rule on the
   bucket has to be removed first, and put back afterwards.
