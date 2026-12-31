[← Back to README](../README.md)

# Joining storyboard clips

By default every shot of a storyboard is rendered on its own. A shot can instead **continue** from the shot before it: the new clip starts from the end of the previous one and carries on its movement and sound.

## Set up once

1. Install the [ComfyUI-H3-Motion-Context](https://github.com/NikoDemon80/ComfyUI-H3-Motion-Context) nodes in ComfyUI.
2. Register `data/workflows/minimax_ref2va_continue_api.json` as a `ref2v` preset (MiniMax, ref2va) and pick it as the storyboard's video preset. It also renders ordinary shots. If your own workflow uses other models or settings, copy them into it first.

Any other workflow works too if it has the three nodes titled `MS_CONTEXT_LATENT`, `MS_CONTEXT` and `MS_SAVE_LATENT`.

## Use it

1. In the timeline, click the circle between two clips: ✂ is a cut, ∞ means that the later shot continues. The clip picks up from the last frames of that shot, so from its last beat. Shots are numbered through the whole storyboard, so the first shot of a scene continues from the last shot of the scene before it. Only shot 1 cannot continue.
2. Both prompts are then **out of date**. They are compiled again by themselves, a few seconds later or at the latest when you film. A prompt you wrote yourself is not replaced: Metascan asks before filming it.
3. Click **Update film**. A shot that continues waits until the one before it is done. If a clip fails, only the shots that continue from it stop; rendering the next one goes on from there.
4. **Export film** joins the chosen takes of all shots into one video in the storyboard's folder. ⋯ → **Export this scene** does it for one scene.

**How the shot is written.** A shot that continues is written as a continuation. The beat writer is told where the previous shot left everyone, how it is framed and what its camera does. The first beat starts inside that moment, in the same framing and without a cut, and goes on with whatever was moving. When you set this on a shot that already has beats, Metascan offers:

- **Rewrite…**: write the beats again as a continuation. This is the smoothest result.
- **Open on the same framing**: keep your beats, and give the opening ones the previous shot's size, angle and lens.

Neither runs by itself then: the shot has to see the end of the previous one first (next section). A beat whose text names a framing ("close on her hands") is not reworded by **Open on the same framing**; edit it yourself.

**The real ending counts.** Before a continued shot renders, the vision model looks at the last two seconds of the take it continues from: where people are, how they stand, what they hold and what is still moving. A clip does not always end the way the script says, so filming then writes the shot's beats and dialogue again from what the take shows, unless they were already written from that take. The video prompt is compiled from the new beats. In a scene rendered in one go this happens shot by shot, each after the take before it.

- Until the previous shot has a take, beats can only follow the plan. The shot says so, beside the film.
- Another take of the previous shot, or picking another one, means new beats at the next render.
- These stay as they are: beats you edited or matched with **Open on the same framing**, beats with images or a prompt of their own, lines you wrote, scenes built from a template, storyboards without an outline, and any shot whose video prompt you wrote yourself.
- The scene's ⋯ → **Undo the last rewrite** brings the beats back as they were before the render; they are then kept.
- If the take cannot be looked at, or the new beats cannot be written, the old beats are rendered and a warning on the prompt says so. If only the dialogue cannot be written, the shot is not rendered; render it again.

To approve every clip yourself, film the shots one at a time (**Film this shot**) and click the take you like before you film the next.

When the beats stay as they are, Metascan still compares the first beat with that picture. If the plan was "she reads the note in her hand" but the take ends with her only touching it, the video prompt says "She picks up the note." before your text. What has already happened is left out instead of played twice. The shot's ⋯ → **Video prompt** shows the line the prompt starts with. Your beats and a prompt you wrote yourself are not changed. If the take contradicts the next shot (someone or something it needs is not in the picture), the shot says so; it is still rendered, so check it, then render the earlier shot again, pick another take, or rewrite this one. **Rewrite…** looks at the take as well, if there is one; without one it follows the plan.

ComfyUI and the vision model take turns on the GPU for this, so every continued shot takes longer. A take is looked at once, and again when you change the first two beats of the shot that follows it. The look waits until no other ComfyUI job of Metascan is queued or running. Without a vision model, or if it fails, the opening comes from the shot's **Ends with** text, and a warning on the prompt says so when it failed.

**Which take is used.** The take marked **in film** is the one the next shot continues from and the one that goes into the joined video. It is the newest take until you click another. If you change it afterwards, render the next shot again; joining warns you when two takes do not follow from each other.

**When a take is out of date.** A take is marked **(older)**, and its shot **out of date**, when the shot no longer matches what it was filmed from: its text, camera, dialogue, sound, length, cast, scene, look, clip LoRAs or aspect ratio. Take the edit back and the take is good again. A shot that continues from an out-of-date shot is out of date too.

A take rendered before you switched to this preset has no saved ending, so a shot cannot continue from it. Render it once more.

**A change of framing.** When the shot size, angle or lens differs from the end of the previous shot, the clip holds the old framing for about a second and then cuts. The same happens when the next scene plays in another place or at another time of day (the scene's **Location** and **Time**; without a location, its **Setting**): the clip shows the old place for about a second, then cuts to the new one.

**Joining scenes.** Each scene is joined into its own file. When the next scene continues from this one, its weak ending is left out, so the two files follow one another.

## Geiru drop

H3's last frames are often weak. With this on (**Advanced settings** in the ⋯ menu, on by default), the next clip starts 0.7 seconds before the previous clip's end and makes that part again. The joined video leaves the weak part out. A clip opened on its own still has those extra 0.7 seconds at its end, so use **Join takes into one video** rather than placing the clips side by side in an editor.

A take rendered before the next shot was set to continue has no extra part to give up. The next clip then starts from its very last frames, and nothing is cut from it. Render the earlier shot again as well if you want the weak ending hidden.

## Limits

A joined shot shares its clip with the frames it carries over:

| Shot | Longest |
|---|---|
| On its own | 15.1 s |
| Continues | 14.2 s |
| Continues, and is continued with Geiru drop | 13.5 s |

A change of framing takes another 1.25 s. The bar under the shot shows the limit that applies.

Each take keeps a file of about 8 MB in the library's `clip_latents` folder, deleted with the take. ComfyUI keeps its own copy in its output folder.
