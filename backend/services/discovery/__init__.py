"""
Discovery Engine v3 — "albums you'll love, found where your taste points".

  graph.py     unified weighted artist-similarity graph (Last.fm + Deezer)
  signals.py   seeds (who you love / dislike), outcome learning, lane posteriors
  albums.py    which album to suggest: entry points, library gaps, fresh releases
  engine.py    the recommender: kindred propagation + gap + fresh lanes, Thompson
               allocation between lanes driven by real outcomes
  frontier.py  best-first crawler: spends a small API budget expanding only the
               most promising unexplored corners of the music graph

See engine.py for the full model description.
"""
