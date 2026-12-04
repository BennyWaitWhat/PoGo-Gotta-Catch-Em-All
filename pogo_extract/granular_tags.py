"""Granular tag membership: turn each coarse keep reason into a SPECIFIC, self-explaining tag.

User 2026-09-02: "your labels dont make sense ... i need the reason theyre kept" and then "you have the
ability to make up to 100 tags ... im sure you can label 1st 2nd 3rd, best ul, best gl, actually ranked
ul and gl, etc. cmon."

Before this, one tag ('Variant Floor') covered 1,939 mons and said nothing useful on a tag chip, and
'Shadow Best' hid the fact that the engine keeps THREE different shadows (best IV, best GL, best UL).
Here every reason is spread into tags a player can act on, named in the user's vocabulary rather than
engine identifiers ('Last Copy', not 'dex_only_copy'; 'Safety Hold', not 'rank_unknown').

LABELS ONLY. This module derives tag membership from decisions keep_policy ALREADY made -- it reads
policy_reasons.json and never changes a keep/transfer verdict. build_tagsets asserts the Transfer pile is
untouched, and the ordinals here are computed with the SAME sort the engine uses
(-iv, -cp, uid_hex) so a tag's "#1" is the same mon the engine ranked first.
"""
import collections
import json
import math
import os
import re
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, 'system', 'scripts'))

import keep_config
from costume_forms import is_costume_form            # noqa: F401  (kept: callers rely on the import chain)
import evolvable_forms
from pvp_iv_rule import pvid, VIABILITY_MARGIN
import pattern_pools   # pattern-pooled lines: Variant ordinals run over the whole pattern pool (2026-09-08)
from references import LEGENDARY_IDS, MYTHICAL_IDS, ULTRA_BEAST_IDS, PARADOX_IDS

_REGSUF = ('_alolan', '_galarian', '_hisuian', '_paldean')
_IV = lambda r: (r['iv_total'] or 0)
# THE engine sort. Must stay identical to keep_policy.topn or a tag's "#1" stops being the engine's #1.
_RANK = lambda r: (-_IV(r), -(r.get('cp') or 0), r['uid_hex'])

# Colours are PokemonTagColor and are valid 0-8 ONLY. 9 makes AddTag report success while the tag never
# materialises -- that cost three wrong diagnoses on 2026-09-02 (a 14-tag account cap, a name filter and a
# creation rate limit, none of which were real).
_COLOURS = 9

# ===========================================================================
# THE TAG VOCABULARY -- every tag build() can EVER emit, whether or not any mon
# qualifies for it today.
#
# WHY THIS EXISTS (D5, 2026-09-07). prune_tags.PLAN used to be derived from
# `build(...)`'s RETURN VALUE -- i.e. from the tags that happened to have >=1
# member on the day it ran. So a tag whose membership fell to zero silently
# DROPPED OUT of the push plan while its tagset file stayed on disk and
# set_db_tags_from_files kept mirroring that frozen file into auth_tag_names
# (that script consumes every .txt, PLAN or not). Result: a tag that is live on
# the phone, live in the DB mirror, has a file -- and is invisible to prune,
# which is the only thing that could ever correct it.
#
# 'Safety Hold' is the proven case: emitted 2026-09-03 for one Enamorus, pushed,
# then that mon's reasons changed to dex_only_copy/rarity/variant_floor. build()
# stopped emitting it, so build_tagsets stopped rewriting Safety_Hold.txt (it
# only writes files for tags build() RETURNS) and prune stopped managing it. On
# 2026-09-07 it looked exactly like a dead legacy tag and was nearly deleted;
# only a file-existence check saved it.
#
# So the plan is now derived from this VOCABULARY, which does not move with the
# data. Every label build() writes comes from a constant below, and build()
# asserts its own output is a subset of all_tags() before returning -- add a new
# label to build() without registering it here and the next run fails loudly
# instead of shipping another half-managed tag.
# ===========================================================================
# League CP caps: game constants, imported from cpm_table.py (single source of truth).
from cpm_table import GL_CAP, UL_CAP

VARIANT_LABELS = ('Variant #1', 'Variant #2', 'Variant #3')
VARIANT_OVERFLOW = 'Variant #4+'
SHINY_SOLE = 'Shiny - Only One'
# THE GATED EVOLVE TAGS (2026-10-25, user picked "D": 'Evolve Gated' did not say what blocks it): an evolve advice whose way
# the game gates -- an item or a lure on every gate -> 'Evolve Needs Item'; any other gate (a task, a buddy walk, a time of
# day, a full moon, a move) -> 'Evolve Needs Task'. The Evolve screen names the exact need.
EVOLVE_ITEM, EVOLVE_TASK = 'Evolve Needs Item', 'Evolve Needs Task'
ITEM_GATES = frozenset({'evolutionItemRequirement', 'lureItemRequirement'})   # evolvable_forms._GATE_KEYS that are items
# POWER UP / 2ND MOVE -- dust advice, never a keep reason. Rule since 2026-09-29 (user: "I only want Rank 1-5 PVP pokemon to have
# their 2nd moves unlocked" / "only want to power pokemon who are ranked in the top 100 of pvpoke" -> 200):
#   'Power Up to 1500' / 'Power Up to 2500': own-stage rank <= keep_config.power_up_rank() in that league, the stage reaches the league, CP
#     under the cap and below the best level that stays under it, the species in pvpoke's top-N META list for the league
#     (pvp.power_up_meta_top; a shadow by its '_shadow' entry); ONE per (league, stage) -- best rank, then highest level; none
#     when a copy of the stage is already at its best level; never 'Power Up to 2500' on a Great League keeper.
#   'Unlock 2nd Move': game_opportunities.second_moves (own-stage rank <= action_rank in a league it can ENTER, no move3) inside
#     the same meta list when pvp.unlock_meta_top > 0. The producers: power_ups(), second_move_ones(); every threshold from keep_config.
POWER_UP_GL, POWER_UP_UL, SECOND_MOVE = 'Power Up to 1500', 'Power Up to 2500', 'Unlock 2nd Move'
# STOP AT <species> (user 2026-09-26, "THEN WHY IS IT TAGGED FOR EVO? EVER WONDERED WHY I KEPT MAKING THAT MISTAKE?" ->
# option 1). Tags ride along through evolution, so an 'Evolve Next' Tympole promised to Palpitoad became a Palpitoad
# still wearing 'Evolve Next' and got evolved again, twice. A copy whose promised stage can itself evolve carries
# 'Stop at <that stage>' INSTEAD of its evolve tags: true before ("evolve to Palpitoad, stop there") and after ("you are
# there, stop"). The names change with the data, so they live in a small REGISTRY (every one ever emitted); one nobody
# needs is pushed empty and retire_tags deletes the shell, exactly like any other empty managed tag.
# WHERE IT ENDS, NOT HOW MANY (2026-10-25, user picked "A"): a tag rides along through evolution, so an evolved Croconaw still
# wore 'Evolve Once' and a half-done 'Evolve Twice' still said Twice -- repeat evolves by mistake. The tag now names the stage
# the advice ends at, true before AND after every step: 'Evolve to Mid' (the target evolves again -- stop there), 'Evolve to
# Final' (the target is the end of the line). 'Evolve Once' / 'Evolve Twice' (2026-09-29) are retired. + the gated pair above,
# and 'Evolve for GL' / 'Evolve for UL' beside them on a PvP comb-up ("I also like to see the separate PVP ones").
EVOLVE_MID, EVOLVE_FINAL = 'Evolve to Mid', 'Evolve to Final'
# THE SECOND FOLD (2026-09-30, user: "So you want me to evolve all the pokemon tagged "Evo UL rank 1-5?"? Even if I have
# dups?" -> "The tag is the bug ... fix it."). 'Evo GL / UL Rank 1-5' sat on EVERY kept copy a later stage ranks top 5
# and read as "evolve this": 13 of its 14 UL members were copies of a stage he already owned as good or better (three
# Pidgeotto beside two Pidgeot #1). An evolve word now sits ONLY where evolving is the advice: 'Evolve for GL' / 'Evolve
# for UL' (was 'Evo Best GL' / 'Evo Best UL') on the one comb-up pick per target (pvp_combup.pick: the evolved copy takes
# that species' Best GL / UL, 2026-10-29), beside the count, and its Best GL / UL chip comes off (the Evolve tag says it). Every OTHER kept copy
# a later stage ranks top 5 wears '<league> 1-5 No Evolve': a top-5 spread (still kept, rule 15b), not the copy to
# evolve -- you own one as good or better, it is your best as it is, or the item / candy is missing (build(), below).
# ONE EVOLVE TAG PER POKEMON (2026-11-15, user: "you have some marked for evo mid and evo final, but then also have the same
# pokemon tagged for ul or gl or some shit. just fix the whole evo system and be clear."). This supersedes "I also like to
# see the separate PVP ones" (2026-09-29): 'Evolve for GL' / 'Evolve for UL' (the league marker beside the count tag on a PvP
# comb-up) are RETIRED. A copy to evolve wears exactly ONE of Evolve to Mid / to Final / Needs Item / Needs Task and no Best
# GL / UL / ML chip (a Best is about the stage it is leaving); the league is in the cull report's which-way line and on the
# evolved copy. The two league 'No Evolve' tags are ONE tag: a LATER stage of its line ranks 1-5 in Great or Ultra League and
# this copy is NOT the one to evolve. Labels only: nothing kept or released changes.
# NO EVOLVE IS ABOUT THE COPY AS IT IS (2026-11-16, user: "the pokemon in "pvp no evolve" tag make no fucking sense."). Built
# from a LATER stage's rank, 47 of its 49 members were nowhere near top 5 on the overlay: a 13/15/15 Pidgey for a Pidgeot UL
# #5 when he owns a #1, nine hundos, and four comb-up picks waiting for a stone -- copies the tool WILL evolve, told not to.
# Now: rank 1-5 in Great or Ultra League as it is now (the GL / UL Rank 1-5 test), it can still evolve (can_still_evolve:
# form, chain, gender), and no evolve advice is on it. The overlay shows #1-5 and evolving would lose that (pvp_combup never
# evolves an own-stage top 5). A copy kept only because a later stage ranks 1-5 wears no PvP chip; its keep (rule 15b) is
# unchanged and both chip audits list it. Labels only.
NO_EVOLVE = 'PvP 1-5 No Evolve'
EVOLVE_ADVICE = os.path.join(HERE, 'system', 'analysis', 'evolve_advice.json')   # {uid: {targets, steps, gated, gate, leagues, source, tags}}
STOP_PREFIX = 'Stop at '
STOP_PREFIXES = ('Stop at ', 'Stop ')            # 'Stop X' when 'Stop at X' would pass 18 characters (no ':' -- a filename)
STOP_REGISTRY = os.path.join(HERE, 'system', 'analysis', 'stop_tags.json')   # [tag name, ...]
STOP_ASSIGN = os.path.join(HERE, 'system', 'analysis', 'stop_assign.json')   # {uid_hex: target speciesId} this cycle
EVO_BEST_GATED = 'Evo Best Gated'   # 2026-09-24: a PvP comb-up (rule 15e) the game gates -- task / buddy walk / time / an
#                                     item he holds. Its own tag: Evolve Gated's label law forbids shinies, comb-ups are not.
EVOLVE_SHINY_GATED = 'Evolve Shiny Gated'   # 2026-09-24: would be Evolve Shiny, but the game gates the evolution (item / task /
#                                             buddy walk / time) -- a to-do, not a promise. Same producer run as Evolve Shiny.
EVOLVE_SHINY = 'Evolve Shiny'   # 2026-09-12: computed by build_tagsets (refresh_evolve_shiny.compute_target) and pushed by
#                                 prune like every other tag -- one writer, one attach fewer. Was an exempt, self-pushing tag.
# 'Shiny #4+' RETIRED 2026-10-25 (user picked "C"): no action and no reason ("first out if the shiny cap tightens"). 'Shiny #1'
# and 'Shiny #2-3' RETIRED 2026-09-09 -- the native Shiny chip lists every shiny.
# 'Shadow' RETIRED 2026-09-09 (user "drop shadow"): the native Shadow chip lists every shadow (240); the engine's
# 224 shadow keepers are simply the shadows not in Transfer. (It had replaced four slot tags earlier the same day.)
# 'Legendary' / 'Mythical' RETIRED 2026-09-09: the game's own Legendary (572) and Mythical (40) chips list them (the
# native Legendary chip does NOT include Ultra Beasts -- measured against the DB roster, 572 = legendaries only).
RARITY_ROSTERS = (('Ultra Beast', ULTRA_BEAST_IDS),)   # 'Paradox' retired 2026-09-23
RARITY_NATIVE = frozenset(LEGENDARY_IDS) | frozenset(MYTHICAL_IDS)   # covered by a native chip -> no tag
RARITY_OTHER = 'Rare Other'
LEAGUES = (('gl', GL_CAP, 'GL'), ('ul', UL_CAP, 'UL'))
# '%s Rank N' is the mon's OWN stage (what the Pokemod overlay prints for the mon on screen). A LATER stage of its line
# ranking top 5 was 'Evo %s Rank N' until 2026-09-30, then '%s 1-5 No Evolve' unless this copy was the one to evolve
# (THE SECOND FOLD above); since 2026-11-16 it has no chip, and No Evolve is an own-stage top 5 that can still evolve.
# User 2026-09-08, a 0/15/15 Raboot: "Why is Raboot tagged as GL rank 1 if... it isnt?" -- it is Raboot #7 /
# Cinderace #1, and one tag said "1".
# GATED to stages that can reach the league cap (user 2026-09-09 "drop 13 + gate"): an under-cap species pins every
# IV to L50, so its hundo ranks "#1" -- true, printed by Pokemod, and useless (UL Rank 1 sat on 352 mons, 89% hundos).
# 'Best GL' / 'Best UL' were RETIRED 2026-09-09 as labels that decided nothing; since 2026-09-23 they label a KEEP
# rule (keep_policy 15d, reasons pvp_best_gl / pvp_best_ul) and are emitted from SIMPLE, not re-derived here.
LEAGUE_TAG_FMTS = ('%s Rank 1-5', '%s #1')   # own stage (Rank 1 + 2-5 merged 2026-09-23: "call it 1-5 rank"); + can still evolve: NO_EVOLVE
# '%s #1' (2026-11-28, user: "im confused which tags only have my ranked #1 in gl and ul?", offered 'GL #1' / 'UL #1': "yes,
# then cull."): the members of '%s Rank 1-5' whose own stage is #1 -- the same gate, the same copies left out. Labels only.

# 'Location Card' RETIRED 2026-09-09 (same day it was merged): the native Location Background + Special Background
# chips list every holder (54 + 239 = 293 = the DB count).

# Reasons that are already specific: renamed out of engine-speak into the user's words.
SIMPLE = {
    'hundo': 'Hundo', 'nundo': 'Nundo', 'legacy': 'Legacy Moves',
    # evolve_1 / evolve_2: no SIMPLE label -- the advice table names them by where they end (EVOLVE_COUNT_TAGS, 2026-10-25)
    'adventure_effect': 'Adventure Effect',
    'origin': 'Traded by E+F',
    'protected': 'Never Cull',           # was 'Protected'
    'mighty': 'Never Cull',              # 2026-09-09: one member ("kinda useless") -- folded into the keep-all label
    'pvp_spread': '0-15-15',          # was 'PvP Spread' (2026-09-23): only your named trophy spreads
    # BACK 2026-09-23 as a KEEP AXIS (user: best GL + best UL of every species and species+form -> "'Best GL' +
    # 'Best UL'"). Retired 2026-09-09 as labels that decided nothing; they now label keep_policy rule 15d, so the
    # tag set equals the reason set exactly (audit_tags EXACT) and a pvp_best-only keeper is covered.
    # SHOWN AS 'My Best ...' since 2026-11-18 (user: "I thought those only carried #1 in their rank pokemon"; the rename was
    # offered, his "yes"): the tag is HIS best copy for that league, whatever its rank. Only the tag's name and file change --
    # rule 15d, the reasons and the prose keep the word Best; the old names are in RETIRED_TAGS.
    'pvp_best_gl': 'My Best GL',
    'pvp_best_ul': 'My Best UL',
    'pvp_best_ml': 'My Best ML',     # Master League joins 2026-09-23
    # 2026-09-24 (user: "expanded to everyone so all ul and gl get combed up"): keep rule 15e / pvp_combup.pick -- EVOLVE
    # this one: evolved, it becomes that species' Best GL / UL (2026-10-29). Rank-free. Named 'Evo Best
    # GL / UL' until 2026-09-30 (THE SECOND FOLD above).
    # (2026-11-15) pvp_combup_gl / _ul carry no label of their own any more: the advice table gives the copy its ONE evolve tag
    # 2026-12-04 (user: "please remember to make the most of the ones i catch ... i also have a purified dex to complete ...
    # some can be purifield to be advantagoues IVs like PVP or hundos"): keep rule purify_first -- a spare shadow held because
    # purifying it gives a Pokedex entry, a hundo or a PvP keeper. The tag is the action; the cull report says what each one gives.
    'purify': 'Purify',
    'rank_unknown': 'Safety Hold',       # was 'Rank Unknown' -- it is a HOLD, not a rank
    'data_incomplete': 'Safety Hold',    # same meaning: kept because the data was not trustworthy
}


# RETIRED TAGS (2026-09-09, user: "I feel like I have too many tags and some are redundant" -> "drop 13 + gate",
# then "there's just one under mighty. kinda useless" -> "re-eval all the tags"). A retired name is never emitted,
# never planned, and has no tagset file; build_tagsets DELETES a stale file for it, prune_tags STRIPS every member it
# still holds on the device (never creates it), and retire_tags.py deletes the empty shell one at a time (DeleteTag is
# rate-limited to 1-3 per session and mass deletes caused collateral -- see tag_ops note 7). Re-adding a name here to
# the vocabulary is a deliberate act: the guard in all_tags() refuses a name that is both.
RETIRED_TAGS = {
    # 2026-11-18 the Best tags are SHOWN AS 'My Best ...' (user: "yes"): prune moves the members, retire deletes these three
    'Best GL':            'renamed My Best GL (2026-11-18): your best copy for the league, not rank #1',
    'Best UL':            'renamed My Best UL (2026-11-18): your best copy for the league, not rank #1',
    'Best ML':            'renamed My Best ML (2026-11-18): your best copy for the league, not rank #1',
    # 2026-11-15 ONE EVOLVE TAG PER POKEMON (user: "just fix the whole evo system and be clear"):
    'Evolve for GL':      'retired (2026-11-15): a copy to evolve wears ONE tag -- Evolve to Mid / to Final / Needs Item / Needs Task',
    'Evolve for UL':      'retired (2026-11-15): a copy to evolve wears ONE tag -- Evolve to Mid / to Final / Needs Item / Needs Task',
    'GL 1-5 No Evolve':   'merged into PvP 1-5 No Evolve (2026-11-15): one tag for both leagues',
    'UL 1-5 No Evolve':   'merged into PvP 1-5 No Evolve (2026-11-15): one tag for both leagues',
    # 2026-10-25 tag clean-up (user picks "A-D"):
    'Evolve Once':        'renamed by where it ends (2026-10-25): Evolve to Mid / Evolve to Final -- true after the evolution too',
    'Evolve Twice':       'renamed Evolve to Final (2026-10-25): a half-done Twice still said Twice',
    'Evolve Gated':       'split (2026-10-25): Evolve Needs Item / Evolve Needs Task -- the tag says what blocks it',
    'Shiny #4+':          'no action and no reason (2026-10-25): the native Shiny chip lists every shiny',
    # 2026-09-30 THE SECOND FOLD (user: "The tag is the bug ... fix it"): an evolve word only where evolving is the advice.
    'Evo Best GL':        'renamed Evolve for GL (2026-09-30): the one copy per target to evolve',
    'Evo Best UL':        'renamed Evolve for UL (2026-09-30): the one copy per target to evolve',
    'Evo GL Rank 1-5':    'split 2026-09-30: the copy to evolve wears Evolve for GL, any other later-stage top 5 GL 1-5 No Evolve',
    'Evo UL Rank 1-5':    'split 2026-09-30: the copy to evolve wears Evolve for UL, any other later-stage top 5 UL 1-5 No Evolve',
    # 2026-09-29 THE FOLD (user: "fix the redundant tags? I either evolve once or evolve twice" + "I also like to see the
    # separate PVP ones"): every evolve advice is Evolve Once / Evolve Twice (by the number of evolutions to the target),
    # Evolve Gated when the game blocks it, and Evo Best GL / UL beside those on a PvP comb-up. One table: evolve_advice.json.
    'Evolve Next':        'renamed Evolve Once (2026-09-29) -- "Once" says stop, "Next" did not',
    'Stop at Mid Stage':  'folded into Evolve Once / Twice (2026-09-29): the count says where to stop',
    'Evo Best Gated':     'folded into Evolve Gated + the Evo Best GL / UL marker (2026-09-29)',
    'Evolve Shiny':       'folded into Evolve Once / Twice (2026-09-29)',
    'Evolve Shiny Gated': 'folded into Evolve Gated (2026-09-29)',
    'Evolve for Size':    'folded into Evolve Once / Twice (2026-09-29); build_tagsets writes it, no separate push',
    'Showcase':           'lived one pass (2026-09-23): the user wants the chip only on actual XXLs -- rule 7 is XXL-only again, tag XXL',
    # 2026-09-23 tag clean-up (user picks, numbered list):
    'GL Rank 1':          'merged into GL Rank 1-5',
    'GL Rank 2-5':        'merged into GL Rank 1-5',
    'UL Rank 1':          'merged into UL Rank 1-5',
    'UL Rank 2-5':        'merged into UL Rank 1-5',
    'Evo GL Rank 1':      'merged into Evo GL Rank 1-5',
    'Evo GL Rank 2-5':    'merged into Evo GL Rank 1-5',
    'Evo UL Rank 1':      'merged into Evo UL Rank 1-5',
    'Evo UL Rank 2-5':    'merged into Evo UL Rank 1-5',
    'PvP Spread':         'renamed 0-15-15; over-cap spreads are already Best GL/UL',
    'Last Copy':          'never the only reason a mon is kept; every last copy still is',
    'Paradox':            'empty; rarity is covered by the native chips',
    'Rare Other':         'empty; rarity is covered by the native chips',
    'Armored UL':         'one-shot snapshot, never recomputed',
    'Armored ML':         'one-shot snapshot, never recomputed',
    'Armored Trade':      'one-shot snapshot, never recomputed',
    'Armored Release':    'one-shot snapshot, never recomputed',
    'PvP Over Cap':       'lived one hour: over-cap keepers carry PvP Spread instead (rule 15b still keeps them)',
    'Evolve 1':           'identical set to Evolve Next',
    'Evolve 2':           'identical set to Evolve Twice',
    'XXL #1':             'XXL #1 + XXL #2 was exactly XXL',
    'XXL #2':             'XXL #1 + XXL #2 was exactly XXL',
    'Shadow Best GL':     'merged into Shadow (4 tags were 92% the same mons)',
    'Shadow Best UL':     'merged into Shadow',
    'Shadow IV #1':       'merged into Shadow',
    'Shadow IV #2':       'merged into Shadow',
    'Location Card #1-3': 'merged into Location Card (ordinal trivia on a capped axis)',
    'Location Card #4-6': 'merged into Location Card',
    # 'Best GL' / 'Best UL' UN-RETIRED 2026-09-23: now the labels of keep rule 15d (SIMPLE above).
    'GL IV':              'the GL Rank / Evo GL Rank tags say why a PvP keeper is kept',
    'UL IV':              'the UL Rank / Evo UL Rank tags say why a PvP keeper is kept',
    'Mighty':             'one member; the mon is still kept (rule 11) and labelled Never Cull',
    # 2026-09-09 #2 (user: "are any of the tags redundant with the in-game native filters?"): yes, these six.
    'Legendary':          'native Legendary chip (572) lists them; Transfer marks the fodder',
    'Mythical':           'native Mythical chip (40)',
    'Location Card':      'native Location Background + Special Background chips (293)',
    'Event':              'native Event chip + the two Background chips',
    'Shiny #1':           'native Shiny chip (1,481); Shiny - Only One and Shiny #4+ stay',
    'Shiny #2-3':         'native Shiny chip',
    'Shadow':             'native Shadow chip (240); the kept 224 are the shadows not in Transfer',
}

# EVERY KEPT POKEMON CARRIES A REASON (user 2026-11-12: "Every pokemon needs to have a tag for the reason why theyre kept.
# we have extensive tags already, why arent they used?"). NATIVE_COVERED_REASONS (2026-09-09: a native chip -- shiny,
# legendary, shadow, background -- or "one of the last copies of its kind" was the whole label) is GONE: it left 1,181 kept
# copies with no tag. A kept copy no other tag covers wears the Variant rank of its exact look: variant_fill(), below.


def stop_tags():
    """RETIRED 2026-09-29 (folded into Evolve Once / Twice): the vocabulary holds no Stop tag any more. The names ever
    emitted (STOP_REGISTRY + any Stop_*.txt still on disk) are in RETIRED_TAGS so prune strips and retire deletes them."""
    return frozenset()


def _retired_stops():
    out = set()
    try:
        out |= {t for t in json.load(open(STOP_REGISTRY, encoding='utf-8')) if t.startswith(STOP_PREFIXES)}
    except (OSError, ValueError):
        pass
    try:
        out |= {f[:-4].replace('_', ' ') for f in os.listdir(os.path.join(HERE, 'system', 'analysis', 'tagsets'))
                if f.endswith('.txt') and f[:-4].replace('_', ' ').startswith(STOP_PREFIXES)}
    except OSError:
        pass
    return out


def all_tags():
    """Every tag build() can emit. DERIVED from the same constants build() uses, so the two cannot drift."""
    t = set(VARIANT_LABELS) | {VARIANT_OVERFLOW, SHINY_SOLE, POWER_UP_GL, POWER_UP_UL, SECOND_MOVE} | set(EVOLVE_COUNT_TAGS)
    t |= {nm for nm, _ in RARITY_ROSTERS}
    for _lg, _cap, lbl in LEAGUES:
        t |= {fmt % lbl for fmt in LEAGUE_TAG_FMTS}
    t.add(NO_EVOLVE)
    t |= set(SIMPLE.values())
    _both = t & set(RETIRED_TAGS)
    if _both:
        raise SystemExit('granular_tags: %s is in the vocabulary AND in RETIRED_TAGS -- pick one.' % sorted(_both))
    return frozenset(t)


def stage_ranks(r, league):
    """{stage_speciesId: rank} parsed from <league>_chain_ranks ('raboot:7(99.82%);cinderace:1(100.00%)').
    rank_cache writes the mon's OWN stage first, then every later stage of its line."""
    out = {}
    for part in (r.get(league + '_chain_ranks') or '').split(';'):
        part = part.strip()
        if ':' not in part:
            continue
        sid, rest = part.split(':', 1)
        try:
            out[sid.strip()] = int(rest.split('(')[0])
        except ValueError:
            continue
    return out


_DEX = None


def _dex_of():
    """speciesId -> pokedex number, from the game master (cached)."""
    global _DEX
    if _DEX is None:
        gm = json.load(open(os.path.join(HERE, 'pvpoke_gamemaster.json'), encoding='utf-8'))
        _DEX = {p['speciesId']: p.get('dex') for p in gm['pokemon']}
    return _DEX


_BS = None
from pvp_iv_rule import fits as pvp_fits, cp_at as _pvp_cp_at                  # ONE definition, shared with the
#                          keep rule (2026-09-19): the label and the keep cannot disagree about who can enter a league.


def _basestats():
    global _BS
    if _BS is None:
        gm = json.load(open(os.path.join(HERE, 'pvpoke_gamemaster.json'), encoding='utf-8'))
        _BS = {p['speciesId']: p.get('baseStats', {}) for p in gm['pokemon']}
    return _BS


def cp_at_stage(r, sid):
    """This specimen's CP if it were that stage, at the level it is now. None when the stage is unknown."""
    return _pvp_cp_at(sid, r.get('iv_atk'), r.get('iv_def'), r.get('iv_sta'), r.get('level'), _basestats())


def own_and_evo_rank(r, league, viable=None, cap=None):
    """(own_stage_rank, best_later_stage_rank) for 'gl' / 'ul' -- either may be None.
    `viable(sid) -> bool` (optional) drops stages that cannot reach the league cap: an under-cap stage pins
    every IV to L50 and ranks its hundo "#1", which is true and useless as a label (user 2026-09-09)."""
    ranks = stage_ranks(r, league)
    own_sid = pvid(r['species_name'], r.get('form') or 0)
    own = ranks.get(own_sid)
    if own is not None and viable is not None and not viable(own_sid):
        own = None
    # ALREADY OVER THE CAP -> it can never enter that league, because CP only goes up (user 2026-09-19: "some even
    # over the cap"). Three tags were live on mons that cannot play: Gardevoir cp2494 and Charizard cp2500 in Great.
    if own is not None and not pvp_fits(r, own_sid, cap, _basestats()):
        own = None
    # A LATER-STAGE rank is an instruction to EVOLVE, so it must be true for the specimen on screen (2026-09-17):
    # a form that cannot evolve never reaches one (PikachuGofest2026CapYellow was tagged "Evo GL Rank 1" for Raichu),
    # and a gender-locked line only reaches its own branch (a male Snorunt never becomes Froslass). Both gates are
    # the ones the Evolve labels already use -- keep_policy._can_evo and reach().
    if evolvable_forms.row_can_evolve(r) is False:
        return own, None
    _dex = _dex_of()
    # ... and the same for the EVOLVED copy: evolving does not change the level, so if this mon would already be over
    # the cap at that stage it can never enter there either (Wailmer lv27 -> a 1620 CP Wailord, no way back down).
    def _fits(k):
        return pvp_fits(r, k, cap, _basestats())
    later = [v for k, v in ranks.items()
             if k != own_sid and (viable is None or viable(k)) and _fits(k)
             and evolvable_forms.gender_allows(r['pokemon_id'], r.get('gender'), _dex.get(k))]
    return own, (min(later) if later else None)


def can_still_evolve(r):
    """True when this copy can still become a later stage of its line: its form has an evolution branch, its rank chain
    lists a later stage, and its gender reaches one (own_and_evo_rank's gates, without the rank). No Evolve needs it."""
    if evolvable_forms.row_can_evolve(r) is False:
        return False
    own_sid = pvid(r['species_name'], r.get('form') or 0)
    _dex = _dex_of()
    return any(k != own_sid and evolvable_forms.gender_allows(r['pokemon_id'], r.get('gender'), _dex.get(k))
               for lg in ('gl', 'ul') for k in stage_ranks(r, lg))


def is_stop_tag(name):
    return name.startswith(STOP_PREFIXES)


for _t in _retired_stops():
    RETIRED_TAGS.setdefault(_t, 'folded into Evolve Once / Twice (2026-09-29)')

EVOLVE_COUNT_TAGS = (EVOLVE_MID, EVOLVE_FINAL, EVOLVE_ITEM, EVOLVE_TASK)   # exactly one of these on every advised copy
EVOLVE_TAGS = EVOLVE_COUNT_TAGS     # every evolve tag of the vocabulary (2026-11-15: the league markers are retired)


def evolve_tag(gated, gate, final):
    """THE count tag of one advice row: gated -> Needs Item when every gate is an item (ITEM_GATES), else Needs Task; not
    gated -> Evolve to Final when every target ends its line, else Evolve to Mid. `gate` = the row's ', '-joined gate keys."""
    if gated:
        kinds = [g.strip() for g in str(gate or '').split(',') if g.strip()]
        return EVOLVE_ITEM if kinds and all(k in ITEM_GATES for k in kinds) else EVOLVE_TASK
    return EVOLVE_FINAL if final else EVOLVE_MID


def is_final(sid):
    """True when stage `sid` evolves no further in pvpoke's families (the same graph steps_between counts on)."""
    return not _evo_adj().get(sid)
_ADVICE_REASONS = {'evolve_1', 'evolve_2', 'pvp_combup_gl', 'pvp_combup_ul'}              # reasons the table labels, not SIMPLE
_EVO_ADJ = None
LAST_ADVICE = {}                                          # the table build() produced last -- build_tagsets writes it out


def _evo_adj():
    """speciesId -> its evolutions (pvpoke families), for counting the steps to a target."""
    global _EVO_ADJ
    if _EVO_ADJ is None:
        _EVO_ADJ = {q['speciesId']: list((q.get('family') or {}).get('evolutions') or [])
                    for q in json.load(open(os.path.join(HERE, 'pvpoke_gamemaster.json'), encoding='utf-8'))['pokemon']}
    return _EVO_ADJ


def path_between(src, dst):
    """The stages from `src` (exclusive) to `dst` (inclusive), by the pvpoke families; [] when they show no way."""
    adj = _evo_adj()
    # an exact id first; a FORM-suffixed id ('gourgeist_average' for 'gourgeist', 'meowstic_female') only at an '_'
    # boundary -- a plain prefix read 'pidgeotto' as 'pidgeot' and 'pawmo' as 'pawmot' (audit review 2026-09-29)
    same = lambda e: bool(dst) and (e.startswith(dst + '_') or dst.startswith(e + '_'))
    front, seen = [(src, [])], {src}
    for _ in (1, 2, 3):
        nxt, fuzzy = [], None
        for s, p in front:
            for e in adj.get(s, ()):
                if e == dst:
                    return p + [e]
                if fuzzy is None and same(e):
                    fuzzy = p + [e]
                if e not in seen:
                    seen.add(e); nxt.append((e, p + [e]))
        if fuzzy:
            return fuzzy
        front = nxt
    return []


def steps_between(src, dst):
    """Evolutions from stage `src` to stage `dst` (1 or 2 in GO), None when the families show no way."""
    return len(path_between(src, dst)) or None


# THE HUNDO COMB-UP (rules.hundo_combup; user 2026-11-18: "i just want my hundos comb'd up to ya know? like if i have 3 hundo
# charmamander, then id like one for each stage filling in the final evo first", and of a lone hundo Cyndaquil under a hundo
# Typhlosion: "yes, thats how the logic works"). A hundo stays a hundo when it evolves, so 'hundo' is the ONE keep this advice
# does not consume; every other reason and fact of the label law keeps the copy what it is (audit_labels judges the same list).
HUNDO_STAYS = frozenset({'protected', 'legacy', 'location_card', 'xxl', 'mighty', 'dex_only_copy', 'species_min', 'pattern_min',
                         'regular_min', 'align_line', 'rarity', 'adventure_effect', 'shadow_best', 'nundo', 'fused',
                         'pvp_best_gl', 'pvp_best_ul'})
_HUNDO_GRAPH = {}


def hundo_collectible(r):
    """LAW: a collectible (card / costume / background / Max) never wears an Evolve label -- a hundo comb-up included."""
    import evolvable_forms
    return bool((r.get('fresh_natural_art_bg') or 0) or (r.get('fresh_has_location_card') and (r.get('fresh_loc_card_enum') or 0))
                or (r.get('fresh_costume') or 0) or is_costume_form(r.get('fresh_form')) or is_costume_form(r.get('form'))
                or evolvable_forms.max_axis(r.get('fresh_bread_mode')))


def hundo_advice(kept_by, reasons, taken=(), why_not=None):
    """{uid: (target stage, why it stops there or None)}: game_opportunities.hundo_combup over the kept 15/15/15s, each judged by
    the label law first. taken: copies another producer already advises. why_not: a dict to fill with {uid: why it stays}.
    A collectible look (hundo_collectible) stays too. A hundo already BUILT as the stage it is -- its CP within one power-up
    of 500 / 1500 / 2500, or level 50 -- is NOT kept back for that (user 2026-11-18 19:16: "lets revisit the hundos 500cp thing again. if all stages are filled and
    there are extra hundos then they can stay below. for example, 4 hundo charmanders. fill final form first, then middle, then
    1st stage, and the 4th keep as whatever.";
    until then it stayed, which left a later stage empty behind his 500-CP Squirtle): filling the stages comes first, so it
    gives LAST (hundo_combup's last=) -- it goes only when no other free hundo can fill the empty stage.
    A stage is the SPECIES (game_opportunities.hundo_stages, 2026-11-18): a hundo of any form, size or gender there already
    holds it."""
    import contextlib, io
    for _p in (HERE, os.path.join(HERE, 'system', 'scripts')):
        if _p not in sys.path:
            sys.path.insert(0, _p)
    import ae_moves, evolvable_forms, game_opportunities as go, rank_cache as rc
    from pvp_iv_rule import maxcp, GL_CAP, UL_CAP, READY_RANK, VIABILITY_MARGIN, competitive
    with contextlib.redirect_stdout(io.StringIO()):       # keep_policy prints on import
        import keep_policy as kp
    if not _HUNDO_GRAPH:
        gm = json.load(open(os.path.join(HERE, 'pvpoke_gamemaster.json'), encoding='utf-8'))
        _HUNDO_GRAPH['bs'] = {p['speciesId']: p.get('baseStats') or {} for p in gm['pokemon']}
        _HUNDO_GRAPH['nm'] = {}                           # dex number -> the species' name without its form ("Gourgeist")
        for p in sorted(gm['pokemon'], key=lambda p: (len(p['speciesId']), p['speciesId'])):
            _HUNDO_GRAPH['nm'].setdefault(p.get('dex'), (p.get('speciesName') or p['speciesId']).split(' (')[0])
        _HUNDO_GRAPH['g'] = kp.build_evo_graph(gm, {e['pid'] for e in json.load(
            open(os.path.join(HERE, 'pokedex_hundos_live.json'), encoding='utf-8'))['entries']}, with_all=True)
    BS, graph = _HUNDO_GRAPH['bs'], _HUNDO_GRAPH['g']
    try:
        legacy = {e['uid_hex'] for e in json.load(open(os.path.join(HERE, 'legacy_accurate.json'), encoding='utf-8'))}
    except (OSError, ValueError, KeyError, TypeError):
        return {}                                         # a legacy mover could not be seen: no hundo is told to evolve
    hund = [r for r in kept_by.values() if r.get('iv_atk') == 15 and r.get('iv_def') == 15 and r.get('iv_sta') == 15]
    if not hund:
        return {}
    # A HUNDO'S STAGE IS ITS SPECIES (go.hundo_stages; user 2026-11-18 17:20, after his hundo Pumpkaboo (Average) wore Evolve to
    # Final while he held a hundo Gourgeist (Small) and he evolved it: "i dont really give a shit if the hundos are gender
    # different......only the ones with noticable differences (like light and dark hippo). the pumpkin one was BS"). The ids
    # the graph names are FORM-locked, so a size or a regional form read as an empty stage; the stage is the dex species now.
    fold = lambda s: kp.align_key(s, graph[3])
    raw = {r['uid_hex']: set(kp.pvp_later_stages(r, graph)) for r in hund}
    st = {r['uid_hex']: go.hundo_stages(r['pokemon_id'], {fold(t) for t in raw[r['uid_hex']]}, graph[3].get) for r in hund}
    own = lambda r: st[r['uid_hex']][0]
    later = lambda r: set(st[r['uid_hex']][1])
    dep = {}                                               # evolutions left after a stage: the most any of its forms has
    for r in hund:
        k0, lat = st[r['uid_hex']]
        dep[k0] = max(dep.get(k0, 0), graph[2].get(fold(pvid(r['species_name'], r.get('form') or 0)), 0))
        for k, t in lat.items():
            dep[k] = max(dep.get(k, 0), graph[2].get(t, 0))
    depth = lambda k: dep.get(k, 0)
    prot, hk, ae = keep_config.protected_pids(), keep_config.hand_kept(), ae_moves.move_ids()
    rows = list(kept_by.values())
    base0 = _base_form_map(rows)
    cf0 = lambda r: (r.get('form') or 0) or base0.get(r['pokemon_id'], 0)
    form_n = collections.Counter((r['pokemon_id'], cf0(r)) for r in rows)
    if keep_config.line_pool_all():
        import pattern_pools as _ppl
        plk = lambda r: _ppl.pool_key(r['pokemon_id'], r['species_name'], r.get('form') or 0, r.get('gender'))
        pool_n = collections.Counter(plk(r) for r in rows if plk(r))
    else:
        plk, pool_n = (lambda r: None), collections.Counter()
    fc0 = collections.defaultdict(set)                     # the best shiny of a look never evolves (audit_labels' own look)
    for r in rows:
        if (r.get('form') or 0) != 0:
            fc0[r['pokemon_id']].add(r['form'])

    def look(r):
        f = r.get('form') or 0
        if f == 0 and len(fc0.get(r['pokemon_id'], ())) == 1:
            f = next(iter(fc0[r['pokemon_id']]))
        return (r['pokemon_id'], f, r.get('fresh_costume') or 0, evolvable_forms.gender_key(r['pokemon_id'], r.get('gender')))
    look_best = {}
    for r in rows:
        if r.get('fresh_shiny'):
            k = look(r)
            if k not in look_best or ((r.get('iv_total') or 0), r['uid_hex']) > look_best[k]:
                look_best[k] = ((r.get('iv_total') or 0), r['uid_hex'])

    def at_cap(r):
        b, lvl = BS.get(pvid(r['species_name'], r.get('form') or 0)), r.get('level')
        i = int(round((lvl - 1) * 2)) if lvl else -1
        if i >= rc.MAX_LEVEL_IDX:
            return True                                   # maxed as the stage it is (his level-50 Gastly): a finished build
        if not b or i < 0 or not r.get('cp'):
            return False
        nxt = rc.compute_cp(b['atk'], b['def'], b['hp'], 15, 15, 15, rc.CPM[i + 1], False)
        return any(r['cp'] <= cap < nxt for cap in (500, GL_CAP, UL_CAP))

    def blocked(r):
        u, sid = r['uid_hex'], pvid(r['species_name'], r.get('form') or 0)
        sh = 1 if r.get('fresh_alignment') == 1 else 0
        hit = set(reasons.get(u) or ()) & HUNDO_STAYS
        w = ('another advice already has it' if u in taken else
             'protected or kept by hand' if r['pokemon_id'] in prot or u in hk else
             'kept as ' + '/'.join(sorted(hit)) if hit else
             'a legacy move' if u in legacy else
             'Mighty' if keep_config.rule_enabled('mighty') and r.get('fresh_is_strong') == 1 else
             'an Adventure-Effect move' if keep_config.rule_enabled('adventure_effect') and ae and ae_moves.known(r, ae) else
             'the last copy of its form' if (keep_config.rule_enabled('dex_only') and form_n[(r['pokemon_id'], cf0(r))] <= 1
                                              and not (plk(r) and pool_n[plk(r)] > 1)) else
             'the best shiny of its look' if r.get('fresh_shiny') and look_best.get(look(r), (None, None))[1] == u else
             'a collectible look (costume, background, card or Max)' if hundo_collectible(r) else
             'its form cannot evolve' if evolvable_forms.row_can_evolve(r) is False else
             'an own-stage PvP asset' if any(
                 r.get(lg + '_stage') == sid and r.get(lg + '_rank') is not None and r[lg + '_rank'] <= READY_RANK and sid in BS
                 and maxcp(sid, BS) > cap + VIABILITY_MARGIN and (r[lg + '_rank'] == 1 or competitive(lg, sid, sh))
                 for lg, cap in (('gl', GL_CAP), ('ul', UL_CAP))) else None)
        if w and why_not is not None:
            why_not[u] = w
        return w
    got = go.hundo_combup(hund, own, later, depth, blocked, lambda k: _HUNDO_GRAPH['nm'].get(int(k)) or k, last=at_cap)
    out = {}
    for u, (t, why) in got.items():                       # the stage id the graph names (a gendered branch: its own id)
        real = sorted((x for x in raw[u] if fold(x) == st[u][1].get(t)), key=lambda x: (x not in graph[2], x))
        if real:
            out[u] = (real[0], why)
    return out


def evolve_advice(kept, reasons, pile):
    """ONE TABLE for every evolve advice (2026-09-29): {uid: {targets, steps, gated, gate, leagues, source, tags}}.
    Producers, in priority order when a copy is in several: the engine's promises (reasons evolve_1 / evolve_2 +
    promises.json), the PvP comb-ups (pvp_combup_labels.json, status now / gated; hold = no tag), the shiny upgrades
    (refresh_evolve_shiny.compute_target), the showcase picks (sync_evolve_size.picks) and, under rules.hundo_combup, the hundo
    comb-up (hundo_advice: the only producer that may name a 15/15/15). A shiny or size rule that
    cannot run is a HARD stop -- silently dropping its members would strip their tags under the empty-set contract.
    Tags (evolve_tag): a target that evolves again -> Evolve to Mid, the end of its line -> Evolve to Final; a game gate on the
    way -> Evolve Needs Item / Evolve Needs Task instead; ONE tag per copy (2026-11-15: no league marker). Never a pile mon, never a
    fused component."""
    A = os.path.join(HERE, 'system', 'analysis')
    load = lambda n: json.load(open(os.path.join(A, n), encoding='utf-8')) if os.path.exists(os.path.join(A, n)) else {}
    prom, cul = load('promises.json'), load('pvp_combup_labels.json')
    pstop = load('promise_stops.json')                    # why a promise stops short of a later stage (keep_policy, 2026-11-16)
    kept_by = {r['uid_hex']: r for r in kept if not keep_config.is_fused_component(r)}
    import sys as _sys
    for _p in (HERE, os.path.join(HERE, 'system', 'scripts')):
        if _p not in _sys.path:
            _sys.path.insert(0, _p)
    from refresh_evolve_shiny import compute_target       # raises on a broken rule: fail loud, never an empty list
    _sh_detail, _sh_gated, _sh_onward = {}, {}, {}
    _sh = compute_target(why={u: set(v) for u, v in reasons.items()}, detail=_sh_detail, gated=_sh_gated, onward=_sh_onward)
    import sync_evolve_size
    _sz_want, _sz_big = sync_evolve_size.picks(set(pile), why=reasons)   # the reasons given: keep_policy asks before the file is written
    _sz_best = {}
    for e in _sz_big:                                     # one pick per mon: the branch that scores highest
        if e['uid'] not in _sz_best or (e['score_after'] or 0) > (_sz_best[e['uid']]['score_after'] or 0):
            _sz_best[e['uid']] = e
    pad = lambda u: format(int(u, 16), '016x')
    out = {}

    def put(u, targets, source, leagues=(), gated=None, stop=None):
        """`stop`: the producer's own record of why a target that evolves again is where it ends or waits -- the
        which-way line says it (evolve_targets, 2026-11-16). Words only: no tag, audit or keep decision reads it."""
        if u not in kept_by or not targets:
            return
        e = out.get(u)
        if e is None:
            e = out[u] = {'targets': [], 'steps': None, 'final': None, 'gated': False, 'gate': None, 'leagues': [],
                          'source': source, 'tags': []}
            r = kept_by[u]
            src = pvid(r['species_name'], r.get('form') or 0)
            e['targets'] = list(targets)         # the producer's own list (a gender split like oinkologne/oinkologne_female stays a split)
            paths = {t: path_between(src, t) for t in targets}
            st = [len(p) for p in paths.values() if p]
            e['steps'] = min(st) if st else (2 if 'evolve_2' in (reasons.get(u) or ()) else 1)
            e['final'] = all(is_final(t) for t in targets)   # the tag names where it ends (2026-10-25)
            # a gate on ANY stage of the way counts (Happiny -> Chansey -> Blissey is gated at the Chansey step)
            gate = [g for t in targets for s in (paths[t] or [t]) for g in (evolvable_forms.gate_reason(s) or [])]
            if gated is not None:
                e['gated'] = bool(gated) or bool(gate)
            else:
                e['gated'] = bool(gate)
            e['gate'] = ', '.join(dict.fromkeys(gate)) or (gated if isinstance(gated, str) else None)
            if stop and not e['final']:
                e['stop'] = stop
        for lg in leagues:
            if lg not in e['leagues']:
                e['leagues'].append(lg)
    for u, r in kept_by.items():                          # 1. the engine's promises
        rs = reasons.get(u) or ()
        if 'evolve_1' in rs or 'evolve_2' in rs:
            put(u, prom.get(u) or [], 'promise', stop=pstop.get(u))
    for u, v in cul.items():                              # 2. the PvP comb-ups
        if v.get('status') in ('now', 'gated') and v.get('target'):
            put(u, [v['target']], 'combup', leagues=[l for l in v.get('leagues') or [] if l in ('gl', 'ul')],
                gated=(v.get('status') == 'gated'))
    for u, t in _sh_detail.items():                       # 3. the shiny upgrades
        put(pad(u), [t] if isinstance(t, str) else list(t or []), 'shiny', stop=_sh_onward.get(u))
    for u, v in _sh_gated.items():
        put(pad(u), [v.get('target')] if v.get('target') else [], 'shiny', gated=v.get('need') or True,
            stop=_sh_onward.get(u))
    # a showcase pick is an evolution promise too now (bucket 8 under the label law, audit_labels 2026-09-29): never a copy
    # another bucket will not give up -- the last copy of its form, a trophy, protected, legacy, Mighty, Adventure Effect,
    # a card holder, a legendary, a best shadow, a fused component. The XXL badge itself carries through (its point).
    _SIZE_BLOCK = {'protected', 'legacy', 'location_card', 'mighty', 'dex_only_copy', 'species_min', 'pattern_min', 'regular_min', 'align_line', 'rarity', 'adventure_effect',
                   'shadow_best', 'hundo', 'nundo', 'fused'}
    for u, e in _sz_best.items():                         # 4. the showcase picks
        if _SIZE_BLOCK & set(reasons.get(pad(u)) or ()):
            continue
        put(pad(u), [e['target']], 'size', stop=e.get('stop'))
    if keep_config.rule_enabled('hundo_combup'):         # 5. the hundo comb-up (2026-11-18): one hundo per stage, final first
        for u, (t, why) in hundo_advice(kept_by, reasons, set(out)).items():
            put(u, [t], 'hundo', stop={'text': why} if why else None)
    for u, e in out.items():
        e['tags'] = [evolve_tag(e['gated'], e['gate'], e['final'])]   # ONE tag per copy (2026-11-15): no league marker beside it
    return out


def evolve_tags(advice):
    """{tag: set(uid)} from the table."""
    T = collections.defaultdict(set)
    for u, e in advice.items():
        for t in e['tags']:
            T[t].add(u)
    return T

_META = {}


def meta_top(lg, n=None):
    """speciesIds in pvpoke's top-N META ranking for the league (system/analysis/pvpoke_rankings/rankings-<cap>.json,
    sorted by score; refreshed with the game master). N defaults to keep_config pvp.power_up_meta_top; 0 = every species."""
    n = keep_config.pvp('power_up_meta_top') if n is None else n
    from pvp_iv_rule import meta_top as _one_reader        # ONE reader (2026-11-11): the Best GL/UL keep gate uses it too
    return _one_reader(lg, n)                              # None = unknown list or n 0: no meta gate (never silently empty)


def meta_ok(r, own, lg, n=None):
    """Is this copy's species in the league's top-N meta? A shadow copy is judged as its '<id>_shadow' entry."""
    top = meta_top(lg, n)
    if top is None:
        return True
    if (r.get('fresh_alignment') or 0) == 1:
        return (own + '_shadow') in top or own in top
    return own in top


def power_ups(kept, reasons):
    """{'gl': set, 'ul': set} of uids for 'Power Up GL' / 'Power Up UL' (rule at POWER_UP_GL above), plus
    {(uid, league): (level now, best level)} for the report. `kept` = in-bag rows minus the pile."""
    from pvp_iv_rule import pvid, maxcp, true_level, _cp_at_index, VIABILITY_MARGIN
    from cpm_table import MAX_LEVEL_IDX
    BS = _basestats()
    # USER 2026-09-29: "I also only want to power pokemon who are ranked in the top 100 of pvpoke" -- an own-stage rank 1-N
    # (keep_config.power_up_rank(): pvp.power_up_rank since 2026-11-18, else pvp.action_rank) copy of a species inside pvpoke's top-N META ranking for that league (power_up_meta_top),
    # under the cap and below the best level that stays under it; ONE per (league, stage): the best rank, then the highest
    # level (five Azumarills do not need five power-ups). A twin already at its best level satisfies the stage.
    _AR = keep_config.power_up_rank()           # the Power Up tags' own line (2026-11-18: "only tag ranked #1 pokemon for now")
    cand = collections.defaultdict(list)        # (league, stage) -> [(rank, level now, best level, uid)]
    for r in kept:
        if keep_config.is_fused_component(r):
            continue
        own = pvid(r['species_name'], r.get('form') or 0)
        b = BS.get(own)
        if not b or r.get('iv_atk') is None:
            continue
        for lg, cap in (('gl', GL_CAP), ('ul', UL_CAP)):
            if r.get(lg + '_stage') != own or (r.get(lg + '_rank') or 9999) > _AR:
                continue
            if not maxcp(own, BS) > cap + VIABILITY_MARGIN or (r.get('cp') or 0) > cap:
                continue
            if not meta_ok(r, own, lg):
                continue
            if lg == 'ul' and ('pvp_best_gl' in (reasons.get(r['uid_hex']) or ())
                               or (r.get('gl_stage') == own and (r.get('gl_rank') or 9999) <= keep_config.pvp('ready_rank') and (r.get('cp') or 0) <= GL_CAP)):
                continue                        # a Great League keeper: powering it for Ultra would burn it
            lv = true_level(r, BS)
            best = max((i for i in range(MAX_LEVEL_IDX + 1)
                        if _cp_at_index(b, r['iv_atk'], r['iv_def'], r['iv_sta'], i) <= cap), default=None)
            if lv is None or best is None:
                continue
            cand[(lg, own)].append((r[lg + '_rank'], lv, 1 + best / 2.0, r['uid_hex']))
    out, detail = {'gl': set(), 'ul': set()}, {}
    for (lg, _own), lst in cand.items():
        if any(lv >= bl for _k, lv, bl, _u in lst):
            continue                            # a copy of this stage is already at its best level
        _k, lv, bl, u = min(lst, key=lambda x: (x[0], -x[1], x[3]))   # best rank, then closest to done
        out[lg].add(u)
        detail[(u, lg)] = (lv, bl)
    return out, detail


def second_move_ones(kept):
    """uids for 'Unlock 2nd Move': own-stage rank 1-N (keep_config pvp.action_rank; user 2026-09-29: "I only want Rank 1-5
    PVP pokemon to have their 2nd moves unlocked") in a league it can enter, no second charged move."""
    import game_opportunities
    live = {r['uid_hex']: r for r in kept if not keep_config.is_fused_component(r)}
    _n = keep_config.pvp('unlock_meta_top')
    return {x['uid'] for x in game_opportunities.second_moves(list(live.values()))
            if x['rank'] <= keep_config.pvp('action_rank')
            and (not _n or meta_ok(live[x['uid']], pvid(live[x['uid']]['species_name'], live[x['uid']].get('form') or 0),
                                   {'Great': 'gl', 'Ultra': 'ul'}[x['league']], _n))}


def _base_form_map(rows):
    """keep_policy's form-0 normalisation, including its regional guard."""
    c = collections.defaultdict(collections.Counter)
    for r in rows:
        fo = r.get('form') or 0
        reg = ((r.get('form_region') or '')).strip().lower()
        if fo and reg in ('', 'normal', 'kantonian', 'none', 'null') \
                and not any(x in pvid(r['species_name'], fo) for x in _REGSUF) and not is_costume_form(fo):   # 2026-09-23
            c[r['pokemon_id']][fo] += 1
    return {p: m.most_common(1)[0][0] for p, m in c.items() if len(m) == 1}


def _maxcp_fn():
    """L50 hundo CP per speciesId, for the league-viability gate."""
    # was: a REGEX SCRAPE of compute_all_ranks.py's source for its CPM literal. That is
    # duplication with extra steps and breaks silently if the literal moves; cpm_table.py
    # is the single source of truth (defect D4).
    from cpm_table import CPM as cpm, MAX_LEVEL_IDX
    gm = json.load(open(os.path.join(HERE, 'pvpoke_gamemaster.json'), encoding='utf-8'))
    bs = {p['speciesId']: p['baseStats'] for p in gm['pokemon']}

    def maxcp(sid):
        b = bs.get(sid or '')
        if not b:
            return 0
        return max(10, math.floor((b['atk'] + 15) * math.sqrt(b['def'] + 15)
                                  * math.sqrt(b['hp'] + 15) * cpm[MAX_LEVEL_IDX] ** 2 / 10))
    return maxcp


_deco = lambda r: r.get('costume_decoration_id') if (r.get('costume_decoration_id') and str(r.get('costume_decoration_id')) != '0') else 0


def _full_rows(rows):
    """Dict rows with EVERY column. Callers pass sqlite3.Row (build_tagsets) or dicts (the CLI), and build_tagsets'
    projection is NARROWED -- it has no fresh_shiny. A missing column would read as "not shiny" and silently mis-tag
    1,479 mons, so SELECT * is re-read here rather than trusting whatever the caller happened to select. (Same reasoning
    as the "SELECT * IS DELIBERATE" notes in the audits.)"""
    rows = [r if isinstance(r, dict) else keep_config.row_dict(r) for r in rows]
    if rows and 'fresh_shiny' not in rows[0]:
        _c = sqlite3.connect(os.path.join(HERE, 'pokemon.db'))
        _c.row_factory = sqlite3.Row
        rows = [keep_config.row_dict(r) for r in _c.execute('SELECT * FROM pokemon WHERE in_bag=1')]
        _c.close()
    return rows


def _cf_of(rows):
    """keep_policy's form-0 fold as a function of the row (_base_form_map)."""
    base = _base_form_map(rows)
    return lambda r: (base.get(r['pokemon_id'], r.get('form') or 0) if not (r.get('form') or 0) else r.get('form'))


def _ladder_key(r, cf):
    """The look a copy's ladder slot is counted in (the engine's rule 1a / 1b key): its pattern pool, else species + form
    (+ gender where the game draws the two differently, 2026-09-23), then costume, decoration, background and Max mode --
    a costume / background / Max copy holds a slot on ITS OWN ladder (2026-10-25)."""
    return ((pattern_pools.pool_key(r['pokemon_id'], r['species_name'], r.get('form') or 0, r.get('gender'))
             or (r['pokemon_id'], cf(r), evolvable_forms.gender_key(r['pokemon_id'], r.get('gender'))))
            + (r.get('fresh_costume') or 0, _deco(r), r.get('fresh_natural_art_bg') or 0, r.get('fresh_bread_mode') or 0))


def look_key(r, cf):
    """A copy's EXACT LOOK: the ladder's look with shiny, shadow and the location card on top -- each its own collectible
    with its own keep rule (the shiny cap, the shadow bests, the per-card cap). -1 = a card whose id was never read."""
    return _ladder_key(r, cf) + (1 if r.get('fresh_shiny') else 0, 1 if r.get('fresh_alignment') == 1 else 0,
                                 (r.get('fresh_loc_card_enum') or -1) if r.get('fresh_has_location_card') == 1 else 0)


def _fill_ranks(items):
    """PURE. items: [(look, sort key, uid, state)] -- state: an int = the Variant number the copy already wears, 'bare' =
    no tag at all, 'tagged' = another tag (it still holds its place), 'trophy' = a hundo / nundo (no place, as on the
    ladder). -> {uid: n} for the bare copies: the place in its look, counted on from the number a copy above it wears, so
    a rank never claims more than the copy holds."""
    g = collections.defaultdict(list)
    for it in items:
        g[it[0]].append(it)
    out = {}
    for lst in g.values():
        n = 0
        for _lk, _k, u, st in sorted(lst, key=lambda it: it[1]):
            if isinstance(st, int):
                n = max(n + 1, st)
            elif st == 'bare':
                n += 1
                out[u] = n
            elif st == 'tagged':
                n += 1
    return out


def variant_fill(rows, pile, sets):
    """EVERY KEPT POKEMON CARRIES A REASON (user 2026-11-12: "Every pokemon needs to have a tag for the reason why theyre
    kept. we have extensive tags already, why arent they used?"). Until then 1,181 kept copies wore no tag at all: a native
    chip (shiny, legendary, shadow, background) or "one of the last copies of its kind" was the whole explanation.
    A kept copy NO tag covers wears the Variant rank of its EXACT LOOK (look_key): its place among the kept copies of that
    look by IV, CP, uid -- a hundo / nundo aside (a trophy holds no slot, as on the ladder), a copy with another tag
    counted. 'Variant #2' on a shiny = your 2nd best shiny of that look; on a 3rd Unown A = the 3rd A you keep.
    sets: {tag: uids or (uid, label) pairs} as built so far (Transfer is ignored). -> {label: {uid}} to ADD.
    LABELS ONLY: nothing that decides a keep reads this. Remote Trade never offers a 'Variant #1' (remote_trade_picks)."""
    rows = _full_rows(rows)
    cf = _cf_of(rows)
    labels = list(VARIANT_LABELS) + [VARIANT_OVERFLOW]
    tagged, wears = set(), {}
    for t, members in sets.items():
        if t == 'Transfer':
            continue
        us = {m[0] if isinstance(m, (tuple, list)) else m for m in members}
        tagged |= us
        if t in labels:
            wears.update((u, labels.index(t) + 1) for u in us)
    items = []
    for r in rows:
        u = r['uid_hex']
        if u in pile or keep_config.is_fused_component(r):
            continue                                  # leaving, or hidden inside a fused Kyurem: no place on any ladder
        st = (wears[u] if u in wears else 'bare' if u not in tagged
              else 'trophy' if (_IV(r) == 45 or (r.get('is_zero') and r['pokemon_id'])) else 'tagged')
        items.append((look_key(r, cf), _RANK(r), u, st))
    out = collections.defaultdict(set)
    for u, n in _fill_ranks(items).items():
        out[labels[min(n, len(labels)) - 1]].add(u)
    return dict(out)


def build(rows, pile, reasons):
    """rows: in_bag dicts. pile: set of Transfer uid_hex. reasons: policy_reasons.json.

    Returns {tag_name: set(uid_hex)} covering every KEPT mon at least once."""
    # Callers pass sqlite3.Row (build_tagsets) or dicts (the CLI), and build_tagsets' projection is
    # NARROWED -- it has no fresh_shiny. A missing column would read as "not shiny" and silently mis-tag
    # 1,479 mons, so we re-read SELECT * ourselves rather than trust whatever the caller happened to
    # select. (Same reasoning as the "SELECT * IS DELIBERATE" notes in the audits.)
    rows = _full_rows(rows)
    cf = _cf_of(rows)
    kept = [r for r in rows if r['uid_hex'] not in pile]
    kept_uids = {r['uid_hex'] for r in kept}
    has = lambda u, x: x in (reasons.get(u) or [])
    T = collections.defaultdict(set)

    def ordinal(pool, keyfn, labels, overflow):
        g = collections.defaultdict(list)
        for r in pool:
            g[keyfn(r)].append(r)
        for lst in g.values():
            for i, r in enumerate(sorted(lst, key=_RANK)):
                T[labels[i] if i < len(labels) else overflow].add(r['uid_hex'])

    # --- variant floor: WHERE it sits, not just that it qualified (was one 1,939-member lump) ---
    # a PATTERN-POOLED line (Scatterbug/Spewpa/Vivillon) is one pool per pattern across the whole line, so its
    # ordinals must run over that pool -- the engine's cap did (keep_policy._stage_key via pattern_pools).
    # PER LOOK (2026-10-25): a costume / background / decoration / Max copy holds a slot on ITS OWN ladder (the engine's rule
    # 1a key), so it is ranked there. Pooled with the plain copies, 183 copies wore 'Variant #4+' while sitting #1-#3 on their
    # own look's ladder -- 77 of them its best (a 93% Dynamax Inteleon) -- and Remote Trade spares only Variant #1.
    ordinal([r for r in kept if has(r['uid_hex'], 'variant_floor')], lambda r: _ladder_key(r, cf),
            list(VARIANT_LABELS), VARIANT_OVERFLOW)

    # --- shiny: a sole shiny of a species is a different thing from the 4th dupe ---
    shg = collections.defaultdict(list)
    for r in kept:
        if r['fresh_shiny'] and not keep_config.is_fused_component(r):   # (2026-09-26) fused components hold no ladder slot
            shg[(r['pokemon_id'], cf(r))].append(r)
    # ONLY ONE PER LOOK (2026-09-30, user: "I thought I already had a tag for that? i guess not"): the only kept shiny of
    # its look -- costume (fresh_costume), and gender where the game draws the two differently -- wears Shiny - Only One,
    # not only the only shiny of its species + form (a crowned shiny Cottonee beside two plain ones never got it).
    _look = lambda r: (r['pokemon_id'], cf(r), r.get('fresh_costume') or 0, evolvable_forms.gender_key(r['pokemon_id'], r.get('gender')))
    _nlook = collections.Counter(_look(r) for lst in shg.values() for r in lst)
    for lst in shg.values():
        s = sorted(lst, key=_RANK)
        T[SHINY_SOLE] |= {r['uid_hex'] for r in s if _nlook[_look(r)] == 1}   # the rest: the native Shiny chip

    # --- shadow: RETIRED 2026-09-09 -- the native Shadow chip is the label; Transfer marks the fodder.

    # --- rarity: Legendary / Mythical have a native chip (no tag); Ultra Beast / Paradox / other still need one ---
    for r in kept:
        if has(r['uid_hex'], 'rarity'):
            if r['pokemon_id'] in RARITY_NATIVE:
                continue
            for nm, s in RARITY_ROSTERS:
                if r['pokemon_id'] in s:
                    T[nm].add(r['uid_hex'])
                    break                   # 'Paradox' / 'Rare Other' retired 2026-09-23 -- 'rarity' is native-covered

    # --- PvP: "my best Machamp for Great League" and "a top-5 IV spread" are DIFFERENT questions.
    # ('Best GL' / 'Best UL' are no longer built here: they follow keep_policy's pvp_best_gl / pvp_best_ul reasons.)
    # '%s Rank 1' / '%s Rank 2-5' are NOT gated as of 2026-09-08 (user: "pokemod labels"): Pokemod's overlay
    # shows every stage's stat-product rank at the L50 ceiling, under-cap stages included, and the user reads
    # his bag with that tool. rank_cache stores the viability-AWARE best (a stage that reaches the cap wins;
    # only a chain that never reaches it falls back to the degenerate rank), so this labels exactly what
    # Pokemod prints. Labels only -- keep decisions are unchanged (measured: +658 chips, 0 pile moves).
    # OWN STAGE vs EVOLVED STAGE (2026-09-08). gl_rank/ul_rank is the chain's best VIABLE stage -- for a 0/15/15
    # Raboot that is Cinderace #1 while Raboot itself is #7, and the overlay the user reads shows #7. So:
    #   '%s Rank 1' / '%s Rank 2-5'         = the mon's OWN stage rank (what Pokemod prints for this mon)
    #   'PvP 1-5 No Evolve'                 = that own-stage rank 1-5, in either league, on a copy that can still evolve
    #                                         and is advised to stay (2026-11-16; a LATER stage's rank until then)
    # Both read the per-stage chain rank_cache already stores; nothing is gated (Pokemod labels).
    # GATED (2026-09-09): a stage earns a rank label only if it can reach the league cap (L50-hundo CP above
    # cap + keep_config pvp.viability_margin -- the same test pvp_iv_rule.qualifies uses for the keep decision).
    maxcp = _maxcp_fn()
    _own5_evo = set()                                 # own stage 1-5 and it can still evolve -> No Evolve unless advised (below)
    for league, cap, lbl in LEAGUES:
        _viable = (lambda _cap: (lambda sid: bool(sid) and maxcp(sid) > _cap + VIABILITY_MARGIN))(cap)
        for r in kept:
            if keep_config.is_fused_component(r):
                continue                              # (2026-09-26) fused components hold no ladder slot
            own, _evo = own_and_evo_rank(r, league, viable=_viable, cap=cap)
            if own is not None and own <= 5:
                T[LEAGUE_TAG_FMTS[0] % lbl].add(r['uid_hex'])
                if own == 1:
                    T[LEAGUE_TAG_FMTS[1] % lbl].add(r['uid_hex'])     # 'GL #1' / 'UL #1' (2026-11-28)
                if can_still_evolve(r):
                    _own5_evo.add(r['uid_hex'])

    # An over-cap rank 1-5 keeper gets NO extra chip (user 2026-09-23: "why are they even tagged"). Best GL/UL is
    # USABLE-ONLY since 2026-09-23 (keep_policy 15d: the best copy that can ENTER the league), so an over-cap spread is
    # no longer that league's Best -- it keeps its rule-15b keep and is labelled by whatever else it carries (Best of
    # the other league, a UL Rank chip, 0-15-15, Variant ...). build_tagsets' coverage check still refuses the sync if
    # one carries NO tag at all, and audit_tags_membership refuses it if a pvp_iv_rule GL/UL keeper carries no chip of
    # that league -- the safe direction; the question gets asked then (measured 2026-09-23: 2 such, an Eevee and a
    # Clamperl whose evolved CP is over 1500).

    # --- location card: RETIRED 2026-09-09 -- the native Location/Special Background chips are the label. XXL is
    # covered by the legacy 'XXL' tag build_tagsets writes (top-2 by showcase score, which no search term gives).

    # --- reasons that are already specific: renamed out of engine-speak (SIMPLE, module scope) ---
    for r in kept:
        for rs in (reasons.get(r['uid_hex']) or []):
            if rs in SIMPLE and rs not in _ADVICE_REASONS:   # evolve labels come from the advice table below
                T[SIMPLE[rs]].add(r['uid_hex'])
    # BEST ML ONLY WHERE IT IS NOT A HUNDO (user 2026-09-23). A hundo is always its species' ML best, so on a hundo
    # the chip said nothing the Hundo chip does not. Keep decisions are unchanged -- this is a label.
    T[SIMPLE['pvp_best_ml']] -= {u for u in T[SIMPLE['pvp_best_ml']] if 'hundo' in (reasons.get(u) or ())}
    # ... NOR WHERE IT IS VARIANT #1 (2026-10-25, user picked "B"): your top-IV copy of a stage is its best ML copy, so 420 of
    # the 476 chips repeated the Variant #1 chip beside them. Best ML stays where it is a different copy.
    # ... UNLESS BEST ML IS GATED TO MASTER LEAGUE SPECIES (rules.pvp_top_half_ml; user 2026-11-18: "ml is confusing, because a lot
    # of those pokemon arent competitive in ML" -> "this but hundos not included"): then the chip is his Master League list --
    # the best copy of every species in the top half of pvpoke's list, Variant #1 or not, still never a hundo.
    if not keep_config.rule_enabled('pvp_top_half_ml'):
        T[SIMPLE['pvp_best_ml']] -= T.get(VARIANT_LABELS[0], set())
    # --- EVOLVE ADVICE, ONE TABLE (2026-09-29, see evolve_advice above) ---
    global LAST_ADVICE
    LAST_ADVICE = evolve_advice(kept, reasons, pile)
    for _t, _us in evolve_tags(LAST_ADVICE).items():
        T[_t] |= _us
    # THE SECOND FOLD (2026-09-30, user: "The tag is the bug ... fix it"): a later stage ranks it top 5 but no advice
    # evolves it -> '<league> 1-5 No Evolve' (an evolve tag and No Evolve never sit on one copy); and the copy told to
    # Evolve for <league> drops its Best <league> chip -- the Evolve tag already says it is the one. Labels only: the
    # keep is unchanged (the Best ML-on-a-hundo precedent above).
    # 2026-11-15: ONE No Evolve tag for both leagues, and a copy told to evolve wears NO Best chip (GL / UL / ML), whatever
    # the advice is for -- one message per copy.
    # 2026-11-16: No Evolve = rank 1-5 AS IT IS NOW and it can still evolve (see NO_EVOLVE); a later stage's rank no longer
    # puts it there.
    T[NO_EVOLVE] |= _own5_evo - set(LAST_ADVICE)
    for _lg in ('gl', 'ul', 'ml'):
        T[SIMPLE['pvp_best_' + _lg]] -= set(LAST_ADVICE)
    # ... nor an own-stage rank chip (2026-11-16): under rules.pvp_top_half an own-stage top 5 OUTSIDE pvpoke's top half is no
    # PvP asset, so it may be the copy told to evolve -- its chip would ride along onto a stage where it is false
    for _lg, _cap, _lbl in LEAGUES:
        for _fmt in LEAGUE_TAG_FMTS:                  # the #1 chip too (2026-11-28)
            T[_fmt % _lbl] -= set(LAST_ADVICE)
    # LEGACY MOVES IS A FACT, NOT A KEEP REASON (2026-09-17). The legacy keep axis is now capped (best 10 per species,
    # user "Best 10"), so a copy past the cap that another axis keeps (shiny, dex copy ...) lost its 'legacy' reason --
    # but it still HAS legacy moves, and a label must be true for the mon on screen. Tag every kept legacy mover.
    try:
        _la = json.load(open(os.path.join(HERE, 'legacy_accurate.json'), encoding='utf-8'))
        _leg = {e['uid_hex'] if isinstance(e, dict) else e for e in _la} if isinstance(_la, list) else set(_la)
        T[SIMPLE['legacy']].update(kept_uids & _leg)
    except (OSError, ValueError) as _e:
        raise SystemExit('granular_tags: legacy_accurate.json unreadable (%s) -- Legacy Moves cannot be built' % _e)

    # --- Power Up 1500/2500 + Unlock 2nd Move: dust advice on the rank 1-N meta copies -- see POWER_UP_GL above ---
    _pu, _pud = power_ups(kept, reasons)
    T[POWER_UP_GL] |= _pu['gl']
    T[POWER_UP_UL] |= _pu['ul']
    T[SECOND_MOVE] |= second_move_ones(kept)

    # VOCABULARY GUARD (D5). Every label emitted here must be a REGISTERED tag, because
    # prune_tags.PLAN is built from all_tags() -- not from this return value. An unregistered
    # label would become half-managed exactly as 'Safety Hold' did: build_tagsets writes its file,
    # set_db_tags_from_files mirrors it into auth_tag_names, and prune can never correct it.
    _unknown = set(T) - all_tags()
    if _unknown:
        raise SystemExit('granular_tags.build: emitted %d tag(s) that are NOT in the vocabulary: %s. '
                         'Register the label in the constants at the top of granular_tags.py -- an '
                         'unregistered tag is invisible to prune_tags.PLAN.'
                         % (len(_unknown), sorted(_unknown)))
    return dict(T)


# ===========================================================================
# THE TAG REGISTRY -- the single answer to "is this tag managed, exempt, or dead?"
#
# Three populations of tag exist on the phone, and before 2026-09-07 telling them
# apart took a forensic investigation:
#   1. MANAGED  -- prune_tags pushes the tagset file to the device and verifies
#                  set equality. LEGACY_TAGS + all_tags().
#   2. EXEMPT   -- a real, live tag with a tagset file that prune deliberately
#                  does NOT push, because something else owns it. Listed in
#                  EXEMPT_TAGSETS below WITH ITS OWNER. Never a silent omission.
#   3. ORPHAN   -- a tagset file that is neither. That is a BUG (someone added a
#                  tag emitter without registering it, or retired a tag and left
#                  the file), and audit_registry() raises rather than letting the
#                  next operator guess. It is also the state 'Safety Hold' was in.
# ===========================================================================

# The 11 ORIGINAL tags keep their historical filenames and colours: they already exist on the device
# and renaming one would ORPHAN ITS MEMBERS. (Colours are PokemonTagColor, 0-8 ONLY -- see _COLOURS.)
LEGACY_TAGS = {
    # 'GL IV' / 'UL IV' / 'Evolve 1' / 'Evolve 2' RETIRED 2026-09-09 (see RETIRED_TAGS) -- 7 remain.
    'XXL':           ('XXL.txt',           5),   # the 2 highest showcase points per species (cosmetics fold), XXL only (2026-09-23)
    'Hundo':         ('Hundo.txt',         1),
    'Nundo':         ('Nundo.txt',         2),
    'Traded by E+F': ('Traded_by_E+F.txt', 7),
    'Legacy Moves':  ('Legacy_Moves.txt',  3),
    'Transfer':      ('Transfer.txt',      1),
    # renamed 2026-11-18 from Best GL / UL / ML: each keeps the colour its old tag was made with (tag_order_probe.json, 09-24)
    'My Best GL':    ('My_Best_GL.txt',    1),
    'My Best UL':    ('My_Best_UL.txt',    2),
    'My Best ML':    ('My_Best_ML.txt',    2),
}

# Tagset files that legitimately exist WITHOUT a prune_tags.PLAN entry. Every entry names the script
# that owns the file, so a live-but-unmanaged tag is distinguishable from a dead one AT A GLANCE.
# Adding a file here is a deliberate act; leaving one out makes audit_registry() fail loudly.
EXEMPT_TAGSETS = {
    '6_Transfer.txt': dict(
        tag=None, owner='keep_policy.py',
        why="the raw TRANSFER pile, not a server tag. build_tagsets reads it and re-emits it as "
            "Transfer.txt, which IS managed. set_db_tags_from_files skips it by name for the same "
            "reason. It must never be pushed: there is no 6_Transfer tag on the device."),
    # 'Evolve_Shiny.txt' left the exempt list 2026-09-12: build_tagsets writes it, prune pushes it (EVOLVE_SHINY above).
    # 'Armored_*.txt' (four one-shot hand-pushed snapshots) RETIRED 2026-09-23 -- see RETIRED_TAGS.
}

# Server tag names that are LIVE but not pushed by prune_tags. Derived from EXEMPT_TAGSETS so the two
# cannot disagree. reconcile_tags' managed-set allowlist should be (PLAN | EXEMPT_TAGS).
EXEMPT_TAGS = frozenset(v['tag'] for v in EXEMPT_TAGSETS.values() if v['tag'])


def tagset_dir():
    return os.path.join(HERE, 'system', 'analysis', 'tagsets')


def pushed_files_digest():
    """sha256 over every file the sync pushes or gates on that keep_policy / build_tagsets write: the tagsets, the
    keep reasons, the pile provenance and the evolve advice (2026-09-30, cull speed pick 1). full_audit takes it just
    before the 11 audits; /api/sync skips its keep_policy + build_tagsets re-run only while the files are still those
    exact bytes -- the audited artifact IS the pushed one. Any difference, or a missing digest -> the re-run, as before."""
    import hashlib
    td = tagset_dir()
    an = os.path.dirname(td)
    h = hashlib.sha256()
    for p in (sorted(os.path.join(td, f) for f in os.listdir(td) if f.endswith('.txt'))
              + [os.path.join(an, f) for f in ('policy_reasons.json', 'pile_provenance.json', 'evolve_advice.json')]):
        h.update(os.path.relpath(p, an).encode('utf-8') + b'\0')
        try:
            with open(p, 'rb') as fh:
                h.update(fh.read())
        except OSError:
            h.update(b'<missing>')
        h.update(b'\0')
    return h.hexdigest()


def registry():
    """{tag: (filename, colour)} -- THE push plan. prune_tags.PLAN is exactly this.

    DERIVED, never hand-listed: LEGACY_TAGS (historical filenames/colours, which must not move)
    plus every tag in all_tags(). Deriving from all_tags() rather than from a build() RETURN VALUE
    is the D5 fix -- see the vocabulary comment above. A tag with zero members today keeps its plan
    entry, so it stays managed instead of silently falling out of the push.

    Colours are PokemonTagColor and are valid 0-8 ONLY. 9 makes AddTag report success while the tag
    never materialises (three wrong diagnoses on 2026-09-02 before that was found). Because the index
    now runs over the VOCABULARY, a derived tag's colour is stable across runs; it used to shift
    whenever some unrelated tag gained or lost its last member. tag_ops.create_tag returns early for
    a tag that already exists, so this colour only ever applies to a tag being created for the
    first time -- existing tags keep the colour they were made with.
    """
    plan = dict(LEGACY_TAGS)
    for i, t in enumerate(sorted(all_tags())):
        if t not in plan:
            plan[t] = (filename(t), i % _COLOURS)
    for t, (fn, col) in plan.items():
        if not (0 <= int(col) <= 8):
            raise SystemExit('granular_tags.registry: tag %r got colour %r -- PokemonTagColor is '
                             '0-8. Colour 9 makes AddTag return ok while the tag never appears.'
                             % (t, col))
    return plan


def plan(tags=None):
    """Back-compat shim. Callers wanting the push plan should use registry()."""
    return registry() if tags is None else {t: (filename(t), i % _COLOURS)
                                            for i, t in enumerate(sorted(tags))}


def audit_registry(plan_map=None, td=None, strict=True):
    """Cross-check the registry against the tagset files ON DISK.

    Returns (orphan_files, planned_without_file). ORPHANS ARE FATAL when strict: a .txt with no PLAN
    entry and no EXEMPT_TAGSETS entry is a tag nothing manages -- it still gets mirrored into
    auth_tag_names by set_db_tags_from_files (which consumes every .txt regardless of PLAN) and still
    shows on the phone, so it looks alive while being uncorrectable. That is exactly the state
    'Safety Hold' sat in for four days, and the next operator read it as a dead legacy tag.

    A PLAN entry with NO file is NOT an error -- 'Paradox' and 'Rare Other' are registered and simply
    have no qualifying mon today, and build_tagsets only writes files for tags build() emits. It is
    returned so the caller can SKIP those tags: pushing want=<empty> for a missing file would strip
    every member off the device, which is a membership change nobody asked for.
    """
    plan_map = registry() if plan_map is None else plan_map
    td = td or tagset_dir()
    on_disk = {fn for fn in os.listdir(td) if fn.endswith('.txt') and not fn.startswith('_')}
    planned = {fn for fn, _ in plan_map.values()}
    orphans = sorted(on_disk - planned - set(EXEMPT_TAGSETS))
    missing = sorted(fn for fn in planned if fn not in on_disk)
    if orphans and strict:
        raise SystemExit(
            'granular_tags.audit_registry: %d tagset file(s) exist with NO plan entry and NO explicit '
            'exemption: %s\n'
            '  A file in that state is half-managed: set_db_tags_from_files mirrors it into '
            'auth_tag_names and it shows on the phone, but prune_tags cannot correct it and the next '
            'operator cannot tell it from a dead tag (this is D5, the Safety Hold defect).\n'
            '  FIX ONE OF:\n'
            '   (a) the tag is real and this engine owns it -> register the label in the VOCABULARY '
            'constants at the top of granular_tags.py so registry() picks it up;\n'
            '   (b) another script owns it -> add the filename to granular_tags.EXEMPT_TAGSETS with '
            'its owner and the reason;\n'
            '   (c) it is genuinely dead -> retire it deliberately (NOT by deleting the file behind '
            "prune's back; the tag and its members still live on the phone)." % (len(orphans), orphans))
    return orphans, missing


def filename(tag):
    """THE single filename rule. build_tagsets and prune_tags must both call this -- they diverged once
    ('Variant Floor' -> Top_Of_Kind.txt vs Variant_Floor.txt) and the push silently sent a frozen file
    for hours, leaving the newest catches untagged."""
    # ONLY spaces are swapped. '#' and '+' are legal in filenames (the pre-existing Traded_by_E+F.txt
    # proves it) and they MUST survive, because set_db_tags_from_files derives the tag NAME back from the
    # filename. Mangling them wrote 'Variant n4plus' into the DB mirror while the device held
    # 'Variant #4+', so every granular tag showed as DRIFT despite pushing correctly (2026-09-02).
    return tag.replace(' ', '_') + '.txt'


if __name__ == '__main__':
    if '--selftest' in sys.argv:
        # offline, no data: the counting rule of variant_fill (every kept copy carries a reason, 2026-11-12)
        _f = lambda *its: _fill_ranks([('L', i, u, st) for i, (u, st) in enumerate(its)])
        assert _f(('a', 1), ('b', 2), ('c', 'bare')) == {'c': 3}, 'a bare copy below two ladder holders is the 3rd'
        assert _f(('h', 'trophy'), ('a', 'bare'), ('b', 'bare')) == {'a': 1, 'b': 2}, 'a hundo holds no place'
        assert _f(('a', 'tagged'), ('b', 'bare')) == {'b': 2}, 'a copy with another tag still holds its place'
        assert _f(('a', 3), ('b', 'bare'), ('c', 'bare')) == {'b': 4, 'c': 5}, 'counted on from the number above'
        assert _f(('a', 2), ('b', 'bare'), ('c', 3), ('d', 'bare')) == {'b': 3, 'd': 5}, 'a rank never claims more than it holds'
        assert _fill_ranks([('L', 0, 'a', 'bare'), ('M', 0, 'b', 'bare')]) == {'a': 1, 'b': 1}, 'every look counts alone'
        assert _f() == {}
        _lb = list(VARIANT_LABELS) + [VARIANT_OVERFLOW]
        assert [_lb[min(n, len(_lb)) - 1] for n in (1, 3, 4, 9)] == ['Variant #1', 'Variant #3', 'Variant #4+', 'Variant #4+']
        import inspect                                   # the hundo comb-up: a built copy gives last, it is not kept back
        _hs = inspect.getsource(hundo_advice)
        assert 'last=at_cap)' in _hs and 'if at_cap(r)' not in _hs, 'hundo_advice: pass last=at_cap, never block on it (2026-11-18)'
        # the Power Up tags' OWN rank line (2026-11-18: "only tag ranked #1 pokemon for now"): the builder and the three
        # audits that judge those two tags read keep_config.power_up_rank(), never action_rank (Unlock 2nd Move's line)
        _cfg0 = keep_config.CFG
        try:
            keep_config.CFG = {'pvp': {'action_rank': 2}}
            assert keep_config.power_up_rank() == 2, 'power_up_rank unset / 0 = the action_rank line'
            keep_config.CFG = {'pvp': {'action_rank': 2, 'power_up_rank': 0}}
            assert keep_config.power_up_rank() == 2, 'power_up_rank unset / 0 = the action_rank line'
            keep_config.CFG = {'pvp': {'action_rank': 2, 'power_up_rank': 1}}
            assert (keep_config.power_up_rank(), keep_config.pvp('action_rank')) == (1, 2), 'the Power Up line is its own'
            assert not keep_config.validate(keep_config.CFG), keep_config.validate(keep_config.CFG)
            assert keep_config.validate({'pvp': {'power_up_rank': 101}}), 'power_up_rank has a bound'
        finally:
            keep_config.CFG = _cfg0
        _ps = inspect.getsource(power_ups)
        assert 'keep_config.power_up_rank()' in _ps and "pvp('action_rank')" not in _ps, 'power_ups reads power_up_rank()'
        assert "keep_config.pvp('action_rank')" in inspect.getsource(second_move_ones), 'Unlock 2nd Move keeps action_rank'
        for _fn, _need in (('audit_labels.py', ("if tag == granular_tags.SECOND_MOVE else keep_config.power_up_rank()",)),
                           ('audit_tag_truth.py', ('_PR = keep_config.power_up_rank()', '_rk > _PR or not meta_in(_r, _lg, _PUN)')),
                           ('audit_tags_membership.py', ('_PR3 = keep_config.power_up_rank()',
                                                         '_okp = [(lg, cap, _own3(r, lg, _PR3))',
                                                         'if _own3(r, lg, _PR3) is not None and _mcp3',
                                                         'for lg, cap, rk in _okp:', '_own3(rows[u], lg, _PR3)'))):
            _as = open(os.path.join(HERE, _fn), encoding='utf-8').read()
            assert all(_n in _as for _n in _need), _fn + ': the Power Up tags are judged at keep_config.power_up_rank()'
        print('granular_tags self-test OK')
        sys.exit(0)
    if '--audit' in sys.argv:
        # Offline registry audit -- no DB, no device, no Frida. Run it after touching any tag label.
        if not os.path.isdir(tagset_dir()) or not any(f.endswith('.txt') for f in os.listdir(tagset_dir())):
            # a fresh checkout has no tagsets until the data pull: every tag would read "NO FILE (skipped)" = a false green
            sys.exit('granular_tags --audit: NOT RUN -- no tagset files in %s (fresh checkout? run '
                     '`python tools/pogo_data.py pull` from the repo root first)' % tagset_dir())
        _plan = registry()
        _orph, _missing = audit_registry(_plan, strict=False)
        _vocab = sorted(all_tags())
        print('registry: %d tags (%d legacy + %d vocabulary)  colours all in 0-8'
              % (len(_plan), len(LEGACY_TAGS), len(_vocab)))
        for _t in sorted(_plan):
            _fn, _col = _plan[_t]
            _src = 'legacy' if _t in LEGACY_TAGS else 'vocab'
            _ex = 'file' if os.path.exists(os.path.join(tagset_dir(), _fn)) else 'NO FILE (skipped)'
            print('  %-20s colour=%d  %-24s %-6s %s' % (_t, _col, _fn, _src, _ex))
        print('\nEXEMPT tagsets (live, deliberately NOT pushed by prune_tags):')
        for _fn in sorted(EXEMPT_TAGSETS):
            _e = EXEMPT_TAGSETS[_fn]
            print('  %-20s tag=%-14s owner=%s' % (_fn, _e['tag'] or '(none)', _e['owner']))
        print('\nPLAN entries with no file yet (registered, zero members today -- skipped, NOT '
              'pushed as empty): %s' % (_missing or 'none'))
        print('ORPHAN tagset files (no plan entry, no exemption -- MUST be zero): %s'
              % (_orph or 'none'))
        sys.exit(1 if _orph else 0)

    con = sqlite3.connect(os.path.join(HERE, 'pokemon.db'))
    con.row_factory = sqlite3.Row
    rows = [keep_config.row_dict(r) for r in con.execute('SELECT * FROM pokemon WHERE in_bag=1')]
    TD = os.path.join(HERE, 'system', 'analysis', 'tagsets')
    pile = set(open(os.path.join(TD, 'Transfer.txt')).read().split())
    reasons = json.load(open(os.path.join(HERE, 'system', 'analysis', 'policy_reasons.json'),
                             encoding='utf-8'))
    T = build(rows, pile, reasons)
    kept = len([r for r in rows if r['uid_hex'] not in pile])
    covered = len(set().union(*T.values())) if T else 0
    for k in sorted(T, key=lambda x: -len(T[x])):
        print('%-22s %6d  -> %s' % (k, len(T[k]), filename(k)))
    print('\ntags %d | kept %d | covered %d | uncovered %d' % (len(T), kept, covered, kept - covered))
