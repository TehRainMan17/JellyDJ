"""
JellyDJ Taste Engine (v2 track selection).

Replaces "score = how often you played it" with a probabilistic model of
*how much a user likes a track* plus a separate *fatigue* signal, so that:

  * loved songs come back regularly without monopolising every playlist
    (the old engine's 20-50-track feedback loop), and
  * unheard tracks are chosen because they sit close to things the user
    loves (artist / album / similar-artist / genre evidence), not drawn at
    random from a pool of 1,000+ tracks tied at the same capped score.

Modules
  model.py     — per-user TasteModel: Beta posterior per track + fatigue
  clusters.py  — groups a user's artists into taste clusters (Daily Mixes)
  mixes.py     — Smart Mix builders, persistence, exposure logging
  selection.py — slot-based sampling helpers shared by mixes and the block engine
"""
