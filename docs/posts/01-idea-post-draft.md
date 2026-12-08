# Draft 1: idea post

Title options (pick one):
- **A flipbook where every page is a rented GPU**
- Stop re-rendering the whole movie to fix one scene
- ShotFarm makes AI films on many small GPUs instead of one big wait

Tags: decentralize-ai-hackathon, ai-compute, gpu-cloud, ai-infrastructure, decentralized-storage

Sections 1, 2, 4, 6, 7 and 8 are your own words, lightly tidied. Sections 3 and 5 were written by me because you skipped them.
**Reword those two in your own voice before publishing**, or cut them down. Points marked [CHECK] are corrections to what you said.

---

AI video annoys me. The clips are short, you wait a long time for each one to render, and a lot of the scenes just feel weird.
So you edit, and edit again, and every time you wait longer and spend more money on more GPUs.

Say one part of one scene feels off. Why should I re-render the whole thing? I should only have to re-render that one part,
and it shouldn't cost a lot of money or a lot of waiting, because it's just one part. You shouldn't have to redo the whole act
to fix one moment.

So this is the question I'm trying to answer. Can you fix one shot of an AI film without paying to re-render all of it?

## How films were always made
*(written by me, reword it)* In the 1930s, Disney's lead animators drew only the key poses, and a team of in-betweeners filled in
the frames between them, all at the same time. Decades later, Pixar rendered its films on render farms. Hundreds of computers
each worked on their own frames. Nobody waited for frame 1 to finish before starting frame 2. Most AI video today still works the old
way, with one GPU making one clip after another.

## A flipbook where every page is a GPU
Think of a flipbook. Every page is a GPU. Instead of renting one GPU for hours while it renders the whole video clip by clip, you
rent a bunch of GPUs on Nosana for a short time, each one renders a small part of the video, and then you clip them together.

[CHECK] Here are the honest numbers from our cost model so far. It isn't cheaper in total, because every GPU takes a few minutes
to start, and you pay for that too. For a 2-minute film, 8 GPUs cost about $0.64 against $0.42 for one GPU, but finish in about 10 minutes
instead of 52. The money saving comes from the next part.

The Arweave part makes it like GitHub for a film. Every finished shot is stored permanently. If you change one scene, ShotFarm
renders that scene again, plus the one right after it so the join stays smooth. It reuses everything else. Anyone can take the film,
change the part they don't like, and publish their own version, and the old version keeps working.

## The hard part is the joins
*(written by me, reword it)* If you render every shot separately, the joins look wrong. A user on r/StableDiffusion found that
when you pin the start and end of each clip, the motion stalls at every join, because each clip starts from a standstill.
ShotFarm fixes this by first making a cheap, low-quality rough draft of the whole film, one shot after another. That draft decides
how everything moves and sounds. Then all the final shots render at the same time, each one starting from a short piece of the draft,
so the motion carries across the join. [link to the thread]

## Why decentralized
Everybody can have access to the video and make their own edits, including fun edits. It doesn't belong to one particular person.
Copyright is good, but this is AI, and I like that anyone can pick it up and change it.

## Where it is, and what worries me
Here's what's built. So far I've only tested it on fake GPU nodes.
- The farm splits a film across many GPUs and retries a shot when a GPU dies.
- The rough draft runs first.
- Each join gets a score for how smooth it is.
- Every shot is stored permanently, and an edit re-renders 2 or 3 shots and reuses the rest.

What isn't done yet is real GPU runs on Nosana, using the hackathon credits, and the first public film.

Here's what worries me. Maybe it won't work out, and maybe people won't use it, because cool things keep coming out, like Google's Veo.
Those are expensive, and people associate expensive with good. And honestly, they are good.

## What I'd like from you
Try it out. Try to break it. If you have suggestions, bring them up, and follow along. One thing I'd love to build is this. If a film
someone made with AI doesn't suit you, you pick one scene and remake it the way you want.

The code is at [GitHub link]. In the next post I'll share the first real numbers from Nosana.

*I built ShotFarm with help from AI coding tools. The opinions here are mine.*

---
Images to add: a flipbook diagram where one page is one GPU, and a diagram of the draft, then the parallel finals, then Arweave.
