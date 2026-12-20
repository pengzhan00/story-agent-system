"""Turn the story into editable generation specs (``author='agent'`` drafts).

Idempotent and respectful: a spec that does not exist is created; one the agent wrote earlier is refreshed (new
version) when the story changed; one a person edited (``author='user'``) or locked is never touched.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any

from storyagent.domain import MediaKind
from storyagent.media.ledger import Ledger, LedgerError
from storyagent.media.specs import SpecLocked, SpecRecord, SpecStore

from . import detail, keyframe
from .stages import Ctx
from .video_mode import video_params

PORTRAIT, VOICE, LOCATION = "character.portrait", "character.voice", "scene.keyframe"
KEYFRAME, VIDEO, DIALOGUE = "shot.keyframe", "shot.video", "dialogue.line"
THEME, BGM, SHOT_SFX = "music.theme_song", "music.bgm", "shot.sfx"


def _voice_param(c: dict[str, Any]) -> Any:
    ref = str(c.get("voice_ref_audio", "")).strip()
    if not ref:
        return None
    if ref.startswith("library:"):
        return ref
    return {"audio": ref, "text": c.get("voice_ref_text", ""), "consent": bool(c.get("voice_ref_consent"))}


def _character_loras(ctx: Ctx, ledger: Ledger, shot: dict[str, Any],
                     chars: dict[str, dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """The trained LoRAs of the characters in a shot (``{path, scale}``) and the trigger words that call them up.
    A character's ``lora_ref`` is a file path or ``asset:<id>`` of a trained LoRA; the trigger the trainer recorded
    travels with that asset. The scale is ``[workflow] character_lora_scale`` (1.0 held the face on Krea 2 Turbo and
    on an adult checkpoint alike)."""
    scale = float(ctx.settings.workflow.get("character_lora_scale", 1.0))
    loras: list[dict[str, Any]] = []
    triggers: list[str] = []
    for name in shot["characters"]:
        ref = str(chars.get(name, {}).get("lora_ref") or "").strip()
        if not ref:
            continue
        loras.append({"path": ref, "scale": scale})
        if ref.startswith("asset:"):
            try:
                trigger = str(ledger.get_asset(ref[len("asset:"):]).metadata.get("trigger") or "").strip()
            except LedgerError:
                trigger = ""
            if trigger:
                triggers.append(trigger)
    return loras, triggers


class Seeder:
    def __init__(self, specs: SpecStore, project_id: int) -> None:
        self.specs, self.pid = specs, project_id
        self.created = self.refreshed = self.kept = 0

    def sync(
        self, subject_type: str, subject_id: str, kind: MediaKind, *, slot: str = "main", **fields: Any
    ) -> SpecRecord:
        current = self.specs.current(self.pid, subject_type, subject_id, slot)
        if current is None:
            self.created += 1
            return self.specs.create(self.pid, subject_type, subject_id, kind, slot=slot, author="agent", **fields)
        same = all(getattr(current, k) == v for k, v in fields.items())
        if same:
            return current
        if current.author != "agent" or self.specs.is_locked(self.pid, subject_type, subject_id, slot):
            self.kept += 1
            return current
        try:
            self.refreshed += 1
            return self.specs.edit(self.pid, subject_type, subject_id, slot=slot, author="agent",
                                   note="story changed", **fields)
        except SpecLocked:
            self.refreshed -= 1
            self.kept += 1
            return current

    def dep(self, spec: SpecRecord | None) -> list[dict[str, Any]]:
        return [{"subject_type": spec.subject_type, "subject_id": spec.subject_id, "slot": spec.slot,
                 "version": spec.version}] if spec else []


def _keyframe_model(ctx: Ctx, shot: dict[str, Any]) -> str:
    """The picture model a shot's keyframe is routed to, '' = the plan's own.
    - When ``sfw_image_model`` is set (e.g. an adult plan whose default is Lustify), non-adult scenes route there.
    - When ``adult_image_model`` is set on a restricted project, adult scenes route there instead."""
    adult = {str(t) for t in ctx.settings.workflow.get("adult_scene_types") or ()}
    is_adult = str(shot.get("scene_type") or "") in adult
    sfw = str(ctx.settings.workflow.get("sfw_image_model") or "")
    if sfw:
        return "" if is_adult else sfw
    adult_model = str(ctx.settings.workflow.get("adult_image_model") or "")
    if adult_model and ctx.project.rating != "general" and is_adult:
        return adult_model
    return ""


_COSTUME = re.compile(r"\b(wears|wearing|dressed in|dons|dresses)\b", re.IGNORECASE)


def _identity(template: str) -> str:
    """The character's identity-only description (face, hair, skin, build) with any costume sentence removed,
    so a shot prompt describes clothing per shot instead of copying the character's default outfit."""
    parts = re.split(r"(?<=[.!?])\s+", template)
    return " ".join(p for p in parts if not _COSTUME.search(p)).strip()


def _character_identity(template: str) -> str:
    """A short, clean identity (age, face, hair, skin, build) extracted from a character's English prompt_template,
    with the portrait framing, costume and style/lighting tail removed. Injected verbatim so the same person looks the
    same in every shot instead of relying on the prompter LLM to re-write it."""
    t = _identity(template)
    t = re.sub(r"^A\s+(?:cinematic\s+)?close-up\s+portrait\s+of\s+", "", t, flags=re.IGNORECASE)
    cut = len(t)
    for marker in ("{action}", "{setting}", "lighting", "cinematic", "8k", "resolution", "background", "atmosphere"):
        m = re.search(re.escape(marker), t, re.IGNORECASE)
        if m and m.start() < cut:
            cut = m.start()
    t = t[:cut].strip()
    t = re.sub(r"[^.!?]*$", "", t)  # drop a trailing partial sentence
    return t.strip().rstrip(",;. ")


_FEMALE = re.compile(r"\b(woman|female|girl|lady)\b", re.IGNORECASE)
_MALE = re.compile(r"\b(man|male|boy|gentleman)\b", re.IGNORECASE)
_ORDINALS = ("first", "second", "third", "fourth")


def labelled_identities(names: list[str], chars: dict[str, dict[str, Any]], *, keep_missing: bool = False,
                        anchors: Mapping[str, str] | None = None) -> list[tuple[str, str, str]]:
    """``(label, name, identity)`` of each person in frame. A person is called by the sex their own description gives
    (never by the order they are listed in: a lone man is 'the man'); two of the same sex are told apart as 'the first
    woman' / 'the second woman'. The identity is the person's locked fixed description (``anchors``) when there is one,
    else what the character's English template gives; with ``keep_missing`` a person with neither is still listed (as
    'the person')."""
    found: list[tuple[str, str, str]] = []
    for name in names:
        c = chars.get(name, {})
        own = _character_identity(c.get("prompt_template", "") or c.get("appearance", ""))
        ident = (anchors or {}).get(name) or own
        if not ident and not keep_missing:
            continue
        ident = ident or "a person"
        said = f"{ident} {own}"           # the sex may be told by either of the two descriptions
        noun = "woman" if _FEMALE.search(said) else "man" if _MALE.search(said) else "person"
        found.append((noun, name, ident[0].lower() + ident[1:]))
    total = {noun: sum(1 for n, _, _ in found if n == noun) for noun, _, _ in found}
    seen: dict[str, int] = {}
    out: list[tuple[str, str, str]] = []
    for noun, name, ident in found:
        seen[noun] = seen.get(noun, 0) + 1
        label = f"the {noun}" if total[noun] == 1 else f"the {_ORDINALS[min(seen[noun], 4) - 1]} {noun}"
        out.append((label, name, ident))
    return out


def _character_identities(shot: dict[str, Any], chars: dict[str, dict[str, Any]],
                          anchors: Mapping[str, str] | None = None) -> str:
    """'The woman is ... the man is ...' block for verbatim injection. A person who has a locked fixed description is
    left out: ``detail.fixed_block`` pastes that one (the same words, never two descriptions of one person)."""
    return " ".join(f"{label} is {ident}." for label, name, ident
                    in labelled_identities(shot["characters"], chars, anchors=anchors) if name not in (anchors or {}))


def _source_hash(shot: dict[str, Any]) -> str:
    """A fingerprint of what a shot's prompts are made of (its plan, who is in it, where), to see that it changed."""
    payload = shot["render_payload"]
    keys = ("subject", "scene", "camera", "story", "staging", "continuity", "style")
    body = {"payload": {k: payload.get(k) for k in keys}, "characters": shot["characters"],
            "location": shot["location"]}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()[:16]


def _shot_prompts(ctx: Ctx, shot: dict[str, Any], chars: dict[str, dict[str, Any]], style: dict[str, Any],
                  previous: str, use_llm: bool) -> dict[str, str]:
    payload = shot["render_payload"]
    if not isinstance(payload.get("subject"), dict):
        # an imported or hand-made shot has no plan blocks (subject, scene, camera): its own picture prompt is the
        # whole description, and there is nothing a model could add to it
        text = str(shot.get("visual_prompt") or "").strip()
        return {"image_prompt": text, "video_prompt": text,
                "negative_prompt": str((payload.get("style") or {}).get("negative_prompt", ""))}
    composed = bool(ctx.settings.workflow.get("keyframe_from_references", True))
    worn ={c["name"]: c.get("costume", "") for c in payload["subject"]["characters"]}
    labels = {name: label for label, name, _ in labelled_identities(shot["characters"], chars, keep_missing=True)}
    looks = [{"label": labels[n], "appearance": chars.get(n, {}).get("appearance", ""), "costume": worn.get(n, ""),
              "stable_description": _identity(chars.get(n, {}).get("prompt_template", ""))} for n in shot["characters"]]
    props = payload.get("continuity", {}).get("props", [])
    base_style = keyframe.clean(str(style.get("visual_style", "")))
    plain = ", ".join(x for x in (
        payload["camera"]["shot_type"],
        "; ".join(f"{lk['stable_description'] or lk['appearance']}"
                  + (f", wearing {lk['costume']}" if lk["costume"] else "") for lk in looks),
        "; ".join(f"{p['name']}: {p['description']}" if p["description"] else p["name"] for p in props),
        payload["subject"]["action"], payload["subject"]["expression"], shot["location"], payload["scene"]["lighting"],
        payload["scene"]["time_of_day"], base_style) if x)
    staging = payload.get("staging", {})
    lens = f"{staging['lens_mm']}mm lens" if staging.get("lens_mm") else ""
    opening = ", ".join(x for x in (plain, staging.get("start_pose", ""), staging.get("camera_position", ""), lens)
                        if x)
    # no ending pose here either: a clip told where to end cuts or dissolves into it half way
    motion = ", ".join(x for x in (payload["camera"]["movement"], staging.get("gait", "")) if x)
    fallback = {"image_prompt": opening, "video_prompt": opening + (", " + motion if motion else ""),
                "negative_prompt": payload["style"]["negative_prompt"]}
    card = payload.get("detail") or {}
    if card.get("start_frame"):         # a shot card is the whole description: no second guess by a model
        built = detail.prompts_from_detail(card, base_style,
                                           per_person=bool(ctx.settings.workflow.get("detail_image_people", True)))
        built["negative_prompt"] = ", ".join(x for x in (built["negative_prompt"], fallback["negative_prompt"]) if x)
        return built
    if not use_llm:
        return fallback
    try:
        keys = ("subject", "scene", "camera", "story", "staging")
        context = {"mode": payload.get("mode", "auto"),
                   "duration_sec": payload.get("seconds") or payload["camera"].get("duration_sec")}
        visual_shot = {**{k: payload[k] for k in keys if k in payload}, "generation_context": context}
        data = ctx.run_agent("shot.visual", {"shot": visual_shot,
                                             "characters": looks, "props": props, "scene": shot["location"],
                                             "style": base_style,
                                             "tool_notes": keyframe.guide(with_references=composed),
                                             "previous": previous or "(start)"})
        return {k: str(data.get(k) or fallback[k]) for k in fallback}
    except Exception:  # an LLM hiccup on one shot must not stop the whole stage  # noqa: BLE001
        ctx.extra.setdefault("visual_prompt_fallbacks", []).append(shot["id"])
        return fallback


def _sfx_prompts(ctx: Ctx, shot: dict[str, Any], cues: list[str], use_llm: bool) -> dict[str, tuple[str, float]]:
    """cue -> (English prompt, seconds). Without the agent (or when it fails) the cue itself is the prompt."""
    if not use_llm:
        return {}
    payload = shot["render_payload"]
    try:
        data = ctx.run_agent("sound.cue", {"location": shot["location"],
                                           "action": (payload.get("subject") or {}).get("action", ""),
                                           "time_of_day": (payload.get("scene") or {}).get("time_of_day", ""),
                                           "cues": cues})
    except Exception:  # an LLM hiccup on one shot must not stop the whole stage  # noqa: BLE001
        ctx.extra.setdefault("sfx_prompt_fallbacks", []).append(shot["id"])
        return {}
    return {str(e["cue"]).strip(): (str(e["prompt"]), min(max(float(e.get("duration_sec") or 0), 1.0), 6.0))
            for e in data.get("effects", [])}


def seed_specs(ctx: Ctx) -> dict[str, Any]:
    specs: SpecStore = ctx.spec_store
    seeder = Seeder(specs, ctx.pid)
    store, style = ctx.store, dict(ctx.state.get_data(ctx.pid, "style", {}) or {})
    lang = ctx.project.content_language
    neg = keyframe.negative_prompt(str(style.get("negative_prompt", "")), language=lang)
    visual = str(style.get("visual_style", ""))
    chars = {c["name"]: c for c in store.list_characters(ctx.pid)}
    portraits: dict[str, SpecRecord] = {}
    voices: dict[str, SpecRecord] = {}
    total = len(chars) + 1

    for i, c in enumerate(chars.values()):
        ctx.step(i, total, c["name"])
        extra = ctx.state.get_data(ctx.pid, f"character_extra:{c['name']}", {}) or {}
        prompt = keyframe.image_prompt(extra.get("image_prompt") or c["prompt_template"] or c["appearance"],
                                       language=lang, one=True)
        # one person on an upright canvas: a landscape frame makes the model draw the same person several times
        params: dict[str, Any] = {}
        size = ctx.settings.workflow.get("portrait_size")
        if size and len(size) == 2:
            params.update({"width": int(size[0]), "height": int(size[1])})
        if c["lora_ref"]:
            params["loras"] = [{"path": c["lora_ref"], "scale": 0.8}]
        sfw = str(ctx.settings.workflow.get("sfw_image_model") or "")
        portrait_fields = {"model_ref": sfw} if sfw else {}
        portraits[c["name"]] = seeder.sync(PORTRAIT, str(c["id"]), MediaKind.IMAGE_GENERATE, prompt=prompt,
                                           negative_prompt=keyframe.portrait_negative(neg),
                                           refs=list(c["ref_images"]), params=params,
                                           seed=keyframe.fixed_seed(ctx.pid, f"character:{c['name']}"),
                                           **portrait_fields)
        sample = str(extra.get("voice_sample_text") or ctx.settings.workflow.get("voice_sample_text") or "")
        # ^ the character designer writes a neutral sample; the config value is only the fallback
        vp = {"voice_ref": _voice_param(c)} if _voice_param(c) else {}
        vp["emotion"] = False          # the voice_profile above is a description, not a speaking tone
        voices[c["name"]] = seeder.sync(VOICE, str(c["id"]), MediaKind.AUDIO_TTS, prompt=c["voice_profile"],
                                        text_payload=sample, params=vp)

    locations: dict[str, SpecRecord] = {}
    sfw_scene = str(ctx.settings.workflow.get("sfw_image_model") or "")
    scene_fields = {"model_ref": sfw_scene} if sfw_scene else {}
    for loc in store.list_locations(ctx.pid):
        extra = ctx.state.get_data(ctx.pid, f"location_extra:{loc['name']}", {}) or {}
        locations[loc["name"]] = seeder.sync(
            LOCATION, str(loc["id"]), MediaKind.IMAGE_GENERATE, negative_prompt=keyframe.scene_negative(neg),
            refs=list(loc["ref_images"]),
            prompt=keyframe.scene_prompt(extra.get("image_prompt") or loc["prompt_template"] or loc["description"]),
            seed=keyframe.fixed_seed(ctx.pid, f"location:{loc['name']}"), **scene_fields)

    for m in store.list_music(ctx.pid):
        if m["kind"] == "theme":
            seeder.sync(THEME, str(m["id"]), MediaKind.AUDIO_MUSIC, prompt=m["gen_prompt"], text_payload=m["lyrics"],
                        params={"duration": m["duration_sec"]} if m["duration_sec"] else {})
        else:
            seeder.sync(BGM, str(m["id"]), MediaKind.AUDIO_MUSIC, prompt=m["gen_prompt"],
                        params={"duration": m["duration_sec"]} if m["duration_sec"] else {})

    shots = store.list_shots(ctx.pid)
    use_llm = bool(ctx.params.get("visual_prompts", True))
    previous = ""

    narration_labels = {str(x).strip().lower() for x in
                        (ctx.settings.workflow.get("non_character_speakers") or ()) if str(x).strip()}
    # 旁白只做字幕的口径：workflow.narration_voiced = false 时，不为「旁白/narrator」这类说话人建 TTS spec。
    narration_voiced = bool(ctx.settings.workflow.get("narration_voiced", True))

    def sync_dialogue(shot: dict[str, Any]) -> None:
        """Spoken lines follow the story every time (cheap, deterministic): an edited line reaches its spec."""
        sid = str(shot["id"])
        for idx, line in enumerate(shot["dialogue"]):
            if not narration_voiced and str(line.get("character") or "").strip().lower() in narration_labels:
                continue
            who = chars.get(line["character"])
            vparam = _voice_param(who) if who else None
            seeder.sync(DIALOGUE, f"{sid}#{idx}", MediaKind.AUDIO_TTS, prompt=line.get("emotion", ""),
                        text_payload=line["line"], params={"voice_ref": vparam} if vparam else {},
                        depends_on=seeder.dep(voices.get(line["character"])))

    def sync_sfx(shot: dict[str, Any]) -> None:
        """One sound-effect spec per cue the shot lists; its English prompt is written once (an edit is kept)."""
        cues = [str(c).strip() for c in (shot["render_payload"].get("audio", {}) or {}).get("sfx_cues", [])
                if str(c).strip()]
        sid = str(shot["id"])
        if not cues or all(specs.current(ctx.pid, SHOT_SFX, f"{sid}#{i}") for i in range(len(cues))) \
                and not ctx.force():
            return
        written = _sfx_prompts(ctx, shot, cues, use_llm)
        for idx, cue in enumerate(cues):
            prompt, seconds = written.get(cue, (cue, 0.0))
            seeder.sync(SHOT_SFX, f"{sid}#{idx}", MediaKind.AUDIO_SFX, prompt=prompt, text_payload=cue,
                        params={"duration": seconds} if seconds else {})

    for i, shot in enumerate(shots):
        ctx.step(len(chars) + i, len(chars) + len(shots), f"shot {shot['id']}")
        sid = str(shot["id"])
        have = specs.current(ctx.pid, KEYFRAME, sid)
        carded = bool((shot["render_payload"].get("detail") or {}).get("start_frame"))
        # a shot that has a keyframe spec is left alone, unless a card says what its prompts are now: the card is
        # deterministic (no model call), so a changed card refreshes the spec (an edited or locked spec is still kept).
        # A shot without a card is written again only when what its prompts are made of has changed since they were
        # written (a re-planned shot keeps its id, so it would otherwise keep its old prompt for good).
        source = _source_hash(shot)
        seen = ctx.state.get_data(ctx.pid, f"shot_source:{sid}")
        changed = have is not None and isinstance(seen, dict) and seen.get("hash") != source
        route = _keyframe_model(ctx, shot)
        model_fields: dict[str, Any] = {"model_ref": route} if route else {}
        loras, triggers = _character_loras(ctx, specs.ledger, shot, chars)
        if loras:
            model_fields["params"] = {"loras": loras}
        if have is not None and not ctx.force() and not carded and not changed:
            if seen is None:
                ctx.state.put_data(ctx.pid, f"shot_source:{sid}", {"hash": source})
            if model_fields:
                seeder.sync(KEYFRAME, sid, MediaKind.IMAGE_GENERATE, **model_fields)
            video = specs.current(ctx.pid, VIDEO, sid)
            if video is not None and video.author == "agent":
                seeder.sync(VIDEO, sid, video.kind,
                            params={**video.params, **video_params(shot["render_payload"])})
            sync_dialogue(shot)
            sync_sfx(shot)
            previous = shot["narration"]
            continue
        prompts = _shot_prompts(ctx, shot, chars, style, previous, use_llm)
        deps = [d for n in shot["characters"] for d in seeder.dep(portraits.get(n))]
        deps += seeder.dep(locations.get(shot["location"]))
        refs: list[Any] = []
        for n in shot["characters"]:
            refs += list(chars.get(n, {}).get("ref_images", []))
        shown = prompts["image_prompt"]
        video_shown = prompts["video_prompt"]
        composed = bool(ctx.settings.workflow.get("keyframe_from_references", True))
        lead = shot["characters"][0] if shot["characters"] else f"location:{shot['location']}"
        if shot["characters"]:
            lead = f"character:{lead}"
            ident = " ".join(x for x in (
                _character_identities(shot, chars, detail.anchors_of(ctx.state, ctx.pid, shot["characters"])),
                detail.fixed_block(ctx.state, ctx.pid, shot["characters"], chars, shot["location"])) if x)
            if ident:
                shown = f"{shown} {ident}"
                video_shown = f"{video_shown} {ident}"
            shown = keyframe.image_prompt(shown, language=lang,
                                          with_portraits=composed and any(portraits.get(n) for n in shot["characters"]))
        else:
            shown = keyframe.scene_prompt(shown)
        if triggers:                    # the word that calls a trained face up comes first
            shown = f"{', '.join(triggers)}, {shown}"
        shot_neg =(keyframe.negative_prompt(prompts["negative_prompt"], language=lang)
                    if prompts["negative_prompt"] else neg)
        if not shot["characters"]:
            shot_neg = keyframe.scene_negative(shot_neg)
        key = seeder.sync(KEYFRAME, sid, MediaKind.IMAGE_GENERATE, prompt=shown,
                          negative_prompt=shot_neg, refs=refs, depends_on=deps,
                          seed=keyframe.fixed_seed(ctx.pid, lead), **model_fields)
        seeder.sync(VIDEO, sid, MediaKind.VIDEO_GENERATE, prompt=keyframe.clean(video_shown),
                    negative_prompt=shot_neg, depends_on=seeder.dep(key), params=video_params(shot["render_payload"]))
        ctx.state.put_data(ctx.pid, f"shot_source:{sid}", {"hash": source})
        sync_dialogue(shot)
        sync_sfx(shot)
        previous = shot["narration"]
    ctx.step(total + len(shots), total + len(shots), "done")
    return {"created": seeder.created, "refreshed": seeder.refreshed, "kept_user_edits": seeder.kept,
            "visual_prompt_fallbacks": len(ctx.extra.get("visual_prompt_fallbacks", [])),
            "visual_style_used": bool(visual)}
