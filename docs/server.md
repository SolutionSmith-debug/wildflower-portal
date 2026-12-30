# Set up a real server

## On Render

`render.yaml` describes the whole setup: one small server, a disk, and a secret Render makes up itself.

1. In Render, choose New, Blueprint, and pick this repository.
2. Fill in the three boxes. `WF_BASE_URL` is the address people will use, with `https://`. The other two are the first owner's name and email.
3. Add the same address under Settings, Custom Domains, and add the DNS record Render shows. Do this before anyone signs in, because a passkey only works on the address it was made on.
4. Open Logs and find the owner's sign-in link. It works once, for 3 days. Restart the service to get a new one, until someone has used it.
5. Zip your setup folder, which is shaped like `demo/`. In the portal, choose Load your products and prices.
6. Once the address works, turn off the Render Subdomain setting.

Recipes can come in the same file, under `kitchen` in `setup.json`. On a portal that's already set up, save that part as its own `.json` file and load it under Recipes.

Add the QuickBooks, Microsoft and receipt reading keys from `.env.example` later, under Environment. A new version goes live only when someone presses Manual Deploy.

Render copies the disk every day and keeps seven days. Also use Settings, Setup and backup, Download a backup, and keep that file somewhere else. Restoring a backup is a command, described below. Copy `WF_SECRET` somewhere safe too.

## On your own server

You need a small server with Docker, and a web address for it. One process is enough, because the portal keeps its data in one SQLite file.

1. Copy `.env.example` to `.env`. Set `WF_BASE_URL` to the `https://` address and `WF_SECRET` to the output of `python -m app.manage new-secret`. Keep a copy of the secret somewhere safe, because the saved QuickBooks sign-in can't be read without it.
2. Put your real products, prices and stores in a folder shaped like `demo/`. It can also hold `logo.png`, `photos/`, and `bowl.jpg` and `oats.jpg` in `email/` for the invoice emails. Keep that folder out of this repository.
3. Load the folder, then make the owner's sign-in link:

   ```sh
   docker compose build
   docker compose run --rm -v /path/to/your/folder:/setup:ro portal python -m app.manage setup /setup
   docker compose run --rm portal python -m app.manage add-user "Their Name" their-email
   docker compose up -d
   ```

4. Point an HTTPS tunnel or proxy at port 8000. The container only listens on the server itself, so nothing else can reach it.
5. Open the owner's link on their phone and add a passkey.

If a proxy sits in front, set `WF_CLIENT_IP_HEADER` to the header it puts the visitor's address in. Do this only when the portal can't be reached any other way, because a visitor could fake that header.

## Backups

```sh
docker compose exec portal python -m app.manage backup /data/backups
```

This makes one zip with the database, photos, receipts and shared files, and it's safe while the portal runs. Schedule it daily and copy the zip somewhere else. It has customer details in it, so keep it private. The `.env` file isn't included.

To restore, start with an empty data folder:

```sh
python -m app.manage restore portal-20270301-060000.zip
```

Everyone signs in again afterward. Try a restore once before you rely on it.

## If something's wrong

- **Someone lost their phone:** remove them under Settings, Team, or run `python -m app.manage new-link their-email`.
- **An invoice or email is stuck:** it shows up under Needs you with the reason. Nothing is lost while QuickBooks or email is down.
- **Moving to a new version:** back up, pull, then `docker compose up -d --build`. Database changes apply by themselves.
