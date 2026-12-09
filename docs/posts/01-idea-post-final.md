# A flipbook where every page is a rented GPU

AI video annoys me. The clips are short, you wait a long time for each one to render, and a lot of the scenes just feel weird. So you edit, and edit again, and every time you wait longer and spend more money on more GPUs.

Say one part of one scene feels off. Why should I re-render the whole thing? I should only have to re-render that one part, and it shouldn't cost a lot of money or a lot of waiting, because it's just one part. You shouldn't have to redo the whole act to fix one moment.

So this is the question I'm trying to answer. Can you fix one shot of an AI film without paying to re-render all of it?

## Films were never made one frame at a time

In the 1930s, Disney's lead animators drew only the key poses. A whole room of in-betweeners then drew the frames between those poses, all at once. Later, Pixar rendered its films on render farms, where hundreds of computers each worked on their own frames. Nobody waited for frame 1 to finish before starting frame 2. Most AI video today still uses one GPU that makes one clip after another.

## A flipbook where every page is a GPU

Think of a flipbook. Every page is a GPU. Instead of renting one GPU for hours while it renders the whole video clip by clip, you rent a bunch of GPUs on Nosana for a short time. Each GPU renders one shot, and then you clip the shots together.

Here are the numbers from my cost model so far. Running many GPUs isn't cheaper in total, because every GPU takes a few minutes to start, and you pay for that too. For a 2-minute film, 8 GPUs cost about $0.64 against $0.42 for one GPU, but they finish in about 10 minutes instead of 52. The money saving comes from the next part.

The Arweave part makes it like GitHub for a film. Every finished shot is stored permanently. If you change one shot, ShotFarm renders that shot again, plus the one right after it so the join stays smooth. It reuses everything else. Anyone can take the film, change the part they don't like, and publish their own version, and the old version keeps working.

## The hard part is the joins

If you render every shot on its own, the joins look wrong. People in [this r/StableDiffusion thread on clip chaining for MiniMax H3](https://www.reddit.com/r/StableDiffusion/comments/1vhppmv/clip_chaining_for_minimax_h3_motion_and_audio/) found that when you pin the first and last frame of each clip, the motion stalls at every join, because each clip starts from a standstill.

So ShotFarm first makes a cheap, low-quality rough draft of the whole film, one shot after another. That draft decides how everything moves and sounds. Then all the final shots render at the same time. Each one starts from a short piece of the draft, so the motion carries across the join.

## Why decentralized

Everybody can have access to the video and make their own edits, including fun edits. It doesn't belong to one particular person. Copyright is good, but this is AI, and I like that anyone can pick it up and change it.

## Where it is, and what worries me

Here's what's built. So far I've only tested it on fake GPU nodes and a local Arweave test network.

- The farm splits a film across many GPUs and retries a shot when a GPU dies.
- The rough draft runs first.
- Each join gets a score for how smooth it is.
- Every shot gets stored, and an edit re-renders 2 or 3 shots and reuses the rest.

I haven't run it on real Nosana GPUs with the hackathon credits yet, and I haven't made the first public film.

Here's what worries me. Maybe it won't work out, and maybe people won't use it, because cool things keep coming out, like Google's Veo. Those are expensive, and people associate expensive with good. And they are good.

## What I'd like from you

Try it out. Try to break it. If you have suggestions, bring them up, and follow along. One feature I'd love to build lets you take someone's AI film, pick the one scene that doesn't suit you, and remake it the way you want.

The code is on GitHub: https://github.com/nice-bills/shotfarm. In the next post I'll share the first real numbers from Nosana.

*I built ShotFarm with help from AI coding tools. The opinions here are mine.*
