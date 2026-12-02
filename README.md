# AccountDeck 2 for Mac

AccountDeck 2 keeps Claude Code, Codex, Muse Code and Antigravity usage, reset times, and saved logins in one local dashboard.
It lives in your menu bar. Use it with your own accounts on your own Mac user account.

## Requirements

- An Apple silicon Mac (M1 or newer), with macOS Sonoma 14 or newer.
- Internet access for the first install and for sign-in and usage checks.
- Claude Code, Codex, Muse Code, or Antigravity. Use whichever you have; you do not need all four.
  Install and sign in to each client you want to manage. Codex needs its command-line tool,
  and Antigravity needs its own, `agy`.

The installer downloads a pinned Python runtime and its libraries. You do not need Python,
Homebrew, Node, developer tools, or an administrator password. Intel Macs are not supported.

## Install in three steps

1. Download `AccountDeck2-mac.zip` and double-click it in Finder to unzip it.
2. Open the `AccountDeck2-mac` folder. Double-click **Install AccountDeck.command**.
   If macOS blocks it, follow the short Gatekeeper instructions below.
3. Wait for “AccountDeck 2 is installed.” The app opens its dashboard and adds a menu bar icon.
   Allow access to the named login Keychain items when prompted so it can save your logins.

Keep the package folder if you want the uninstall shortcut. You can move or delete it after installing.
To open the app again, use Spotlight or `~/Applications/AccountDeck 2.app`.

## First run

**Claude Code:** AccountDeck saves your current terminal login once it can verify it.
If the list stays empty, check your internet connection and sign in to Claude Code first.
Or choose **Add Account**. A separate Terminal window opens for sign-in. Close that window
when sign-in is finished; only then is the account saved. A private browser window helps you
choose a different account. Repeat to save more accounts.

**Codex, Muse Code and Antigravity:** Their sections show the current login when it can be read.
Choose **Save Current Account** to keep it, or **Add Account** for another login.
Codex adds accounts in a separate folder.
Codex and Muse must keep their login in a file; see Help below.
Antigravity needs no such change. Its **Add Account** opens a Terminal window. Sign in with
Google there, then choose **Save Sign-In**.
If a client is not installed, leave its section alone.

**Switch:** Choose **Switch…** beside a saved account and review the plan. Claude Code terminals
follow the new login on their next message. Codex, Muse and Antigravity switches wait for their sessions to close.
A switch that waits gives up after 30 minutes and changes nothing; confirm it again then.
Settings, MCP definitions, plugins, projects, and transcripts stay shared.

**Rename or remove:** Every saved account, for every client, has a **More** menu (the … button
in its row) with **Rename…** and **Remove…**. Remove makes AccountDeck forget the saved login.
The account itself is not affected, and you can add it again. The Claude Code account your
terminals are using cannot be removed; switch to another one first.

**Claude Ultra resets:** Choose **More → Resets…** on a saved Ultra account to check its Fable
and Full reset offers. The sheet shows remaining uses, expiry, and what each offer restores.
Confirm the account and offer to spend one reset. This does not switch accounts, and auto-switch
never spends resets. Availability comes from Claude and can change. If a result is unconfirmed,
open **Resets…** again to check it; AccountDeck does not repeat the claim.

**Auto-switch:** This applies to Claude Code only. It starts on and needs at least two saved
accounts. It moves your terminals when the account in use reaches 95% of its weekly limit or of
its Fable weekly limit, and it judges the account it moves to by both limits too. One case is
different: when the account in use has stopped working (its week ran out, or it needs sign-in) and
no account has room in both limits, it first moves to an account that still has a little left in
both. If there is none, it moves to an account that has only its Fable limit used up, because
that account still works for the other models. Change it in
**Settings → Auto-Switch**, or turn it off. While the account in use still works, it waits for a usable account with a reading at most
15 minutes old. An account whose usage checks are paused (Claude refused one, for 15 to 60 minutes) is
skipped while the pause lasts and its reading is over 3 minutes old, so a switch never waits on it while
another account is ready. That holds at 99% too: an account that can still be used up is used then, where
older builds waited for the pause to end. An account whose login Claude did not renew is skipped the same
way until AccountDeck asks Claude again, 30 minutes later, or as long as Claude said to wait when that is
longer. Its row says "its login could not be renewed" while its reading is 3 to 15 minutes old, and
"reading N min old" after that. The 99% is the last reading of the account in use. When that
account cannot be read either (its own checks are paused and its reading is over 3 minutes old), it is
not used on unseen: once it is past your threshold, an account that can still be used up is used. An
account your terminals were moved to in the last 15 minutes is the exception. It is used for those 15
minutes first, so moves that come from Claude refusing checks are at least 15 minutes apart. A reading of 99%, a
limit that ran out and a sign-in problem still move your terminals within them. When
the account in use has stopped working and every account it
could move to is paused, it moves to the first of them on that account's last reading, however old, and
the reason it shows says how old. Staying would leave Claude Code with nothing that works. A weekly or
Fable limit that was used up at an account's last reading, taken before that limit's reset time, counts
as refilled 45 seconds after that time, and the account's row says "refilled since its last reading". The
account is read again before it is used. When its checks are paused too, and the account in use has
stopped working, your terminals move to it without that reading, and the reason says so in place of the
reading's age. An automatic switch that fails is not started again at once. It is tried once more
90 seconds later, and your terminals stay where they are until then, unless a new usage reading puts
another account first. If that fails too, the account is
skipped for at least 15 minutes, its row says "switch tried 3 min ago", and the next account is used
meanwhile. (A row that already says why its account waits, such as "Claude paused its checks" or "reading 21 min old", keeps those words.) With no other account that has room, auto-switch waits and says when it tries again. Once the account in use reaches 99%, has used up its Fable limit, or cannot be read (after its first 15 minutes, as above), it stops waiting for that try when an account that can still be used up is ready, and uses that one. A failed early
switch moves to no other account: it waits its own 2 hours.
Right after a weekly limit refills, it waits for a new reading of the
account in use instead of acting on the old number. **Leave out** excludes an account. An automatic
switch has a 10-minute **Undo**. Codex, Muse and Antigravity only switch when you ask.

**Early switch:** **Use weekly allowance before it resets** also starts on. Allowance that is left
when a week resets is lost, so with this on AccountDeck keeps Claude Code on the account whose week
resets soonest. It can move long before 95%, for example when the account in use is only 20% used,
and however far off the other account's reset is. It moves when the other account's weekly limit
resets more than an hour and 5 minutes before the weekly limit of the account in use. Of weeks that reset within
the hour of each other, the one with more room is used first. The other account has to be
one auto-switch could move to at your percentage anyway (room in its weekly and its Fable limit, a
reading at most 15 minutes old, or at most 3 minutes old while its usage checks are paused or its last
check failed), with at least
20% of its week still unused. A week that has not
started is never moved to. The early switch waits 2 hours after any automatic switch, so a switch at
your percentage is not followed by a second one right away. An early switch that failed is tried again
2 hours later. A switch at your percentage still goes to the first account in the order you chose under
**Next account**. Turn the early switch off in **Settings → Auto-Switch** if you want switches only at
your own percentage.

**Your own choice:** When you switch Claude Code accounts yourself, or choose **Undo**, auto-switch
leaves that choice alone for 2 hours. After that the early switch moves the terminals again if
another account's week resets sooner: to keep an account for longer, leave the other one out or
turn the early switch off. It still switches if that account's week runs out or it
needs sign-in, and from then on it switches as usual. A Fable limit that ran out does not undo
your choice, because the account still works for the other models.

**Start at login:** Turn it on in **Settings → Menu Bar & Login**. Closing the dashboard leaves
usage checks running. Choose **Quit AccountDeck 2** from its menu to stop them.

## Uninstall

Quit AccountDeck 2, then double-click **Uninstall AccountDeck.command** in the package folder.
This removes the app, runtime, and start-at-login entry. It keeps saved accounts and settings.

From Terminal, `bash uninstall.sh` does the same thing. To erase saved data too, run
`bash uninstall.sh --delete-data` from the package folder and type `delete` when asked.
The app's vault key remains in login Keychain as **AccountDeck2 vault**; the key alone holds no logins.

## Help and common questions

**macOS blocks the installer (Gatekeeper).** This is an unsigned, unnotarized download.
For a copy you trust, right-click **Install AccountDeck.command**, choose **Open**, then **Open** again.
On newer macOS versions, try opening it once, then use **System Settings → Privacy & Security →
Open Anyway**. See [Apple's instructions](https://support.apple.com/guide/mac-help/mh40616/mac).
If it is still blocked, open Terminal, type `cd `, drag the unpacked folder into Terminal, and press
Return. Then run either of these commands from that folder:

```sh
bash install.sh
```

Or remove the quarantine flag from that trusted package, then double-click the installer again:

```sh
xattr -dr com.apple.quarantine .
```

The same steps apply to the uninstall shortcut. Do not use `sudo` or disable Gatekeeper system-wide.

**Why avoid `/login`, `/logout`, and Log Out?** After saving your accounts, use AccountDeck's
**Add Account** and **Switch…** to change accounts. Logging out in a client can revoke a sign-in
that AccountDeck saved. Use **Sign In Again** if a saved login expires or is revoked.

**Where did Claude Desktop go?** Version 2.1 does not manage Claude Desktop. Sign in and out in Claude Desktop
itself. Accounts an earlier version saved for it are no longer listed. They stay in the data folder, encrypted,
and AccountDeck does not use them. A line about Claude Desktop in the Activity list is history from the earlier
version, and newer lines replace it. If an earlier version was in the middle of a Claude Desktop switch, a notice
says so once: open Claude Desktop and check the account, and sign in again if it is the wrong one. A move bundle
from a PC can still hold Claude Desktop accounts. The import leaves them out and says how many, and that bundle
gets no confirmation code, so the PC keeps its accounts.

**Codex says file storage is required.** AccountDeck exchanges only `auth.json`. In
`~/.codex/config.toml`, set `cli_auth_credentials_store = "file"` (replace an existing value;
do not add a duplicate). Then sign in to Codex with file storage and choose **Save Current Account**.
Keychain-backed Codex logins cannot be switched by this app. Do not share `auth.json`.

**Muse cannot save the current account.** Muse must keep its login in a file. Run
`env -u TBH_CREDENTIAL_BACKEND muse logout`, add `export TBH_CREDENTIAL_BACKEND=file` to `~/.zshrc`,
open a new terminal, and run `muse login`. Then choose **Save Current Account**.
Or use **Add Account** to sign in to a Muse account from AccountDeck.

**Claude Code is read-only.** Custom `CLAUDE_CONFIG_DIR` or `CLAUDE_SECURESTORAGE_CONFIG_DIR`
settings disable terminal login management. Another running copy of AccountDeck can also make it
read-only. Quit the other copy and use your normal Claude Code configuration.

**No usage, or an old reading?** Open the client and confirm you are signed in. Check the network,
then choose Refresh. Last-known readings are labelled; missing usage is never treated as zero.
Client storage formats and usage services can change. An unsupported format may need an app update.

**Where is my data?** Code, runtime, settings, usage history, logs, and the encrypted vault live in
`~/Library/Application Support/AccountDeck2`. The app lives in `~/Applications`.
Do not send your data folder to someone else. Send the distribution zip instead.

**Privacy.** AccountDeck has no cloud account or telemetry. Storage and the dashboard are local;
the server listens only on `127.0.0.1`. Saved sign-ins are encrypted with a key in your login Keychain.
Sign-in, usage, and service-status checks contact the providers. Installation downloads the runtime
from GitHub and libraries from PyPI. The dashboard uses no CDNs.

## Development

Never develop against real logins or the live service. From the repository root, use the installed runtime.
The tests and the demo run on synthetic accounts only:

```sh
PY="$HOME/Library/Application Support/AccountDeck2/runtime/python/bin/python3.14"
ACCOUNTDECK_SAFE_MODE=1 "$PY" -E -s -m unittest discover -s tests -t .
"$PY" -E -s run.py --demo first-run --port 0 --no-browser
"$PY" -E -s tools/slop_scan.py
```

The dashboard tests draw the page in WebKit, the engine of the app's own window. `ACCOUNTDECK_TEST_BROWSER=chrome`
runs them in a headless Chrome instead, found in `$ACCOUNTDECK_TEST_CHROME`, in Playwright's download folder or in
`/Applications`. A dashboard test skips when its engine is missing.
`tools/slop_scan.py` lists code nothing uses. `PY` can select another compatible development runtime.
To try `install.sh` or `uninstall.sh` without touching your real install, pass `--prefix DIR`:
everything then goes below `DIR`, `launchctl` and the Finder registration are skipped, and the app is not opened.
Do not open the app in `DIR` by hand. It has no data folder of its own, so it would run on your real data and
logins. To look at the app without them, use `run.py --demo`.

## License

MIT. See `LICENSE`. `OPEN_SOURCE.md` lists the projects that informed the design and carries the notice
for the code adapted from one of them.
