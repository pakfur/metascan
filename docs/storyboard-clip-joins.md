[← Back to README](../README.md)

# Joining storyboard clips

By default every shot of a storyboard is rendered on its own. A shot can instead **continue** from the shot before it: the new clip starts from the end of the previous one and carries on its movement and sound.

## Set up once

1. Install the [ComfyUI-H3-Motion-Context](https://github.com/NikoDemon80/ComfyUI-H3-Motion-Context) nodes in ComfyUI.
2. Register `data/workflows/minimax_ref2va_continue_api.json` as a `ref2v` preset (MiniMax, ref2va) and pick it as the storyboard's video preset. It also renders ordinary shots. If your own workflow uses other models or settings, copy them into it first.

Any other workflow works too if it has the three nodes titled `MS_CONTEXT_LATENT`, `MS_CONTEXT` and `MS_SAVE_LATENT`.

## Use it

1. Open the later shot and tick **Continue from shot N**. The first shot of a scene cannot continue.
2. Both prompts are then **out of date** (a chip says so). They are compiled again by themselves, a few seconds later or at the latest when you render. A prompt you wrote yourself is not replaced: Metascan asks before rendering it.
3. Render the scene (⋯ → **Render scene video**). A shot that continues waits until the one before it is done. If a clip fails, only the shots that continue from it stop; rendering the next one goes on from there.
4. ⋯ → **Join takes into one video** builds the scene from the chosen takes and puts it in the storyboard's folder.

**Which take is used.** The take with the ✓ is the one the next shot continues from and the one that goes into the joined video. It is the newest take until you click ✓ on another. If you change it afterwards, render the next shot again; joining warns you when two takes do not follow from each other.

A take rendered before you switched to this preset has no saved ending, so a shot cannot continue from it. Render it once more.

**A change of framing.** When the shot size, angle or lens differs from the end of the previous shot, the clip holds the old framing for about a second and then cuts.

## Geiru drop

H3's last frames are often weak. With this on (Settings, on by default), the next clip starts 0.7 seconds before the previous clip's end and makes that part again. The joined video leaves the weak part out. A clip opened on its own still has those extra 0.7 seconds at its end, so use **Join takes into one video** rather than placing the clips side by side in an editor.

## Limits

A joined shot shares its clip with the frames it carries over:

| Shot | Longest |
|---|---|
| On its own | 15.1 s |
| Continues | 14.2 s |
| Continues, and is continued with Geiru drop | 13.5 s |

A change of framing takes another 1.25 s. The bar under the shot shows the limit that applies.

Each take keeps a file of about 8 MB in the library's `clip_latents` folder, deleted with the take. ComfyUI keeps its own copy in its output folder.
