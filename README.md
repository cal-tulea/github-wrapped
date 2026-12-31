# GitHub Wrapped

Spotify tells you what you listened to all year. This tells you what you built.

Run it and you get your year on GitHub as a story you tap through: your first commit, your biggest day, the longest you disappeared for, the hour you do your best work, your top projects and languages, and a quiz to see if you know your own habits. It ends on a card you can screenshot and send to people.

## Try it

You need Python (3.9 or newer) and the [GitHub CLI](https://cli.github.com). On a Mac with Homebrew, that's `brew install gh`.

Sign in to GitHub if you haven't already:

```bash
gh auth login
```

Then get the project and run it:

```bash
gh repo clone cal-tulea/github-wrapped
cd github-wrapped
python3 wrapped.py
```

Your Wrapped opens in the browser. It usually takes a few seconds, or up to a minute or so if you've had a very busy year.

Tap or use the arrow keys to move around, and hold to pause.

## Before you post it

Your Wrapped includes your private repos. It shows their names and quotes two of your commit messages. To make one that's safe to share, leave them out:

```bash
python3 wrapped.py --public-only
```

## Other things you can do

- **Make one for a friend:** `python3 wrapped.py --user their-username`. It only uses their public work, and they don't have to install anything.
- **Go back a year:** `python3 wrapped.py --year 2025`
- **Change the look:** it's all in `template.html`.

## Credits

This is a fan project, not made or endorsed by GitHub or Spotify. The font is GitHub's own [Mona Sans](https://github.com/github/mona-sans), which is free to use under the SIL Open Font License (see `fonts/OFL.txt`).
