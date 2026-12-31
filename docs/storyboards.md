# Storyboards

[← Back to README](../README.md)

A storyboard turns a few sentences into a film. Metascan's local model writes the story, scenes and shots; ComfyUI films them. Everything can be changed at any time, and Metascan works out what a change affects.

## Before you start

You need a language model (**Config → Models**), a running ComfyUI, and a registered MiniMax H3 workflow. Register one on the **Storyboards** page with **Video workflows…**. New storyboards use the newest one that fits.

## From an idea to a film

1. Open **Storyboards** and click **New storyboard**.
2. Write what the story is about and click **Write the story**. Set the length (or an exact number of shots) and the aspect ratio first if you want something other than the standard. With a finished script, use **Start from a script** instead.
3. When it is done you see the film: scenes and shots on the left, the player and a timeline on top, the selected shot below.
4. Click **Update film**. It lists the shots to film and why. Untick any you want to leave out, then start.
5. Click **Export film** to join the shots into one video in your library.

**Story** and **Film** at the top switch between the two pages. **Stop** ends whatever is running on this storyboard.

## The colored dots

| Dot | Meaning |
|---|---|
| Hollow | Not filmed yet |
| Green | The clip matches the story |
| Orange | Something changed since the clip was made; the text beside the takes says what |
| Blue, steady | Being filmed now; it turns green when the clip is in |
| Blue, blinking | Waiting to be filmed, or being written |

Metascan never films by itself, and it keeps every take. For an orange shot, click **New take** to film it again or **Keep this clip anyway** to accept it.

## Changing things

- **A shot:** click it and edit. Changes are saved when you leave the field. A few seconds later the shots after it in the same scene are rewritten to follow, unless you wrote them yourself or they are filmed. One click undoes that.
- **Not happy with a shot's text:** **Rewrite…** lets you say what should be different.
- **A scene:** click its name to edit the place, time, light, mood, music and picture, or to merge it with the next scene.
- **The order:** drag shots and scenes in the list, or use **Alt + ↑ / ↓**.
- **The story itself:** edit it on the **Story** page. A bar offers **Undo my change** or **See what would change**, where you choose the scenes to rewrite. The arc's own text is not rewritten, so edit that too if it no longer fits.
- **The length or number of shots:** set it on the **Story** page, then use **Rebuild the story**. It replaces all scenes and shots, and says exactly what it deletes before it starts.

**Your text is kept** on a shot means Metascan will not rewrite it. Click it to allow that again.

## Cast, places and objects

Each card on the Story page has a description and, for people, a voice. Add a picture so that a character looks the same in every shot; **More** has a second picture, a voice recording and other options. If a card has a picture but no description, **Write the story** first describes the picture, with **Undo**.

**What drives them** on the same page holds each person's part in the story, what they want and how they behave, and how the film talks. The writer reads it for every shot, beat and line, so it is the best place to change a character. How the film talks also sets the language people speak and how much they say.

## Advanced settings

The ⋯ menu at the top has **Advanced settings**: the workflow, video mode, pace, base seed, file names and output folder. Most stories never need them.

## More

- [Joining storyboard clips](storyboard-clip-joins.md): let a shot carry on the motion and sound of the one before it
- [How the story is written](storyboard-compose-pipeline.md): every step in detail
