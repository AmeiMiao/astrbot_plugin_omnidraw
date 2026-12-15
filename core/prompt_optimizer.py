"""提示词副脑优化器。"""
import json
import re
import aiohttp
from typing import Optional
from astrbot.api import logger
from ..models import PluginConfig
from ..constants import APIType
try:
    from ..providers.base import (
        build_chat_completions_endpoint,
        next_api_key,
        read_response_text_limited,
    )
except ImportError:
    # [patched] 兼容旧版 providers/base.py：旧版本没有 read_response_text_limited
    from ..providers.base import build_chat_completions_endpoint, next_api_key

    async def read_response_text_limited(response, max_bytes: int = 256 * 1024) -> str:
        text = await response.text()
        if max_bytes and len(text.encode("utf-8", errors="ignore")) > max_bytes:
            raise ValueError(f"响应超过大小限制 {max_bytes // 1024}KB")
        return text


MAX_OPTIMIZER_RESPONSE_BYTES = 256 * 1024


class PromptOptimizer:
    _NO_PEOPLE_PATTERN = re.compile(
        r"无人|没有人|不(?:要|得|能)?出现(?:任何)?(?:人|人物|角色)|不要人物|不要人像|"
        r"纯(?:食物|静物|风景|房间|室内|场景)|只(?:拍|要)(?:食物|静物|景物)|"
        r"\b(?:no people|no person|without people|without a person|empty room)\b",
        re.IGNORECASE,
    )
    _PEOPLE_REQUEST_PATTERN = re.compile(
        r"人物|人像|角色|女孩|女生|女人|男性|男人|男孩|小孩|儿童|老人|少女|少年|"
        r"模特|厨师|店员|顾客|路人|摄影师|自拍|合影|(?:一个|一名|一位|两名|几名|一群)人|"
        r"(?:她|他)(?:在|正|正在|做|穿|站|坐|躺|拿|看|笑|走|跑|吃|喝|端|切|炒|煮|拍|出镜)|"
        r"(?:鲸鲸|大肥鱼|助理|本人)(?:本人)?(?:在|正|正在|出镜|站|坐|穿|拿|端|切|炒|煮)|"
        r"我(?:在|正|要|穿|站|坐|躺)|手部|手拿|一只手|双手|手臂|胳膊|"
        r"\b(?:person|people|portrait|selfie|girl|woman|man|boy|child|human|character|"
        r"model|chef|waiter|bystander|she|he|her|his)\b",
        re.IGNORECASE,
    )
    _ADDED_PEOPLE_PATTERN = re.compile(
        r"(?:一名|一个|一位|年轻的?|年迈的?)?(?:女孩|女生|女人|男人|男孩|人物|角色|厨师|店员|顾客|路人)|"
        r"(?:她|他)(?:在|正|正在|做|穿|站|坐|躺|拿|看|笑|走|跑|吃|喝|端|切|炒|煮|拍)|"
        r"(?:脸|面孔|人脸|双手|一只手|手臂|胳膊)(?:出现在|伸入|进入|位于|靠近|拿着|端着)|"
        r"\b(?:a|an|the|young|old|adult)\s+(?:young\s+|old\s+)?"
        r"(?:woman|man|girl|boy|person|human|character|chef|cook|waiter|bystander)\b|"
        r"\b(?:she|he|her|his)\b",
        re.IGNORECASE,
    )

    def __init__(self, config: PluginConfig):
        self.config = config

    @classmethod
    def _request_allows_people(cls, prompt: str) -> bool:
        text = str(prompt or "")
        if cls._NO_PEOPLE_PATTERN.search(text):
            return False
        return bool(cls._PEOPLE_REQUEST_PATTERN.search(text))

    @classmethod
    def _optimizer_added_people(cls, prompt: str) -> bool:
        text = str(prompt or "")
        text = re.sub(
            r"\b(?:no|without)\s+(?:people|person|human|character)s?\b",
            "",
            text,
            flags=re.IGNORECASE,
        )
        return bool(cls._ADDED_PEOPLE_PATTERN.search(text))

    async def optimize(self, raw_action: str, count: int = 1, session: Optional[aiohttp.ClientSession] = None, has_reference: bool = False, selfie: bool = False, external_camera: bool = False) -> list:
        if not getattr(self.config, "enable_optimizer", True):
            return [raw_action] * count

        if not raw_action or raw_action.strip() == "":
            return [raw_action] * count

        chain = self.config.chains.get("optimizer", [])
        provider = self.config.get_provider(chain[0]) if chain else (self.config.providers[0] if self.config.providers else None)
        if not provider or not provider.base_url:
            return [raw_action] * count
        if provider.api_type == APIType.GEMINI_OFFICIAL:
            logger.warning("⚠️ [副脑] Gemini 官方节点不兼容 OpenAI Chat 优化协议，已跳过副脑优化。")
            return [raw_action] * count

        endpoint = build_chat_completions_endpoint(provider.base_url)
        api_key = next_api_key(
            provider.id,
            provider.api_keys,
            scope=f"optimizer:{provider.api_type}:{provider.base_url}",
        )
        if not endpoint or not api_key:
            return [raw_action] * count
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

        # ==========================================
        # 🚀 动态风格插槽系统 (Dynamic Style Engine)
        # ==========================================
        style_choice = getattr(self.config, "optimizer_style", "手机日常原生感")
        custom_prompt = getattr(self.config, "optimizer_custom_prompt", "").strip()
        custom_style_hint = custom_prompt
        if custom_prompt and re.search(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]", custom_prompt):
            custom_style_hint = "the custom visual style described by the user, translated into natural English"

        # 普通生图没有人物、也没有人物参考图时，副脑只能优化原有主体，不能凭空加人。
        # 自拍与改图请求仍允许保留参考图里的人物。
        _allow_people = bool(selfie or has_reference or self._request_allows_people(raw_action))

        if _allow_people:
            universal_quality_guardrails = (
                "single coherent image, physically plausible perspective, natural proportions, believable camera distance, "
                "realistic hands and fingers, no extra limbs, no warped joints, no broken anatomy, no duplicated face, "
                "no doll-like symmetry, no waxy skin, no plastic skin, no excessive skin roughness, no excessive smoothing, "
                "no greasy shine, no metallic reflections on skin, no over-sharpened pores, no HDR look, no surreal artifacts"
            )
        else:
            universal_quality_guardrails = (
                "single coherent image, physically plausible perspective, accurate object count, believable scale and distance, "
                "natural materials and textures, no duplicated objects, no warped geometry, no floating items, "
                "no unrequested foreground or background subjects, no person, no human figure, no character, "
                "no face, no hand, no arm, no reflection or silhouette of a person, no text, no watermark, "
                "no HDR look, no surreal artifacts"
            )

        # 五大黄金预设矩阵
        STYLE_PRESETS = {
            "手机日常原生感": {
                "role": "a senior prompt editor for authentic everyday smartphone photography",
                "subject": "ordinary real person or subject with believable proportions, relaxed candid expression, natural skin with balanced micro-texture, subtle pores only where appropriate, no beauty-retouch look, no exaggerated flaws",
                "clothing": "everyday clothing with believable fabric weight, natural wrinkles, normal fit, practical styling, no fashion editorial exaggeration",
                "environment": "specific everyday real-world place, lived-in but not messy, small natural background details, realistic object scale and depth",
                "lighting": "available ambient light from windows, ceiling lights, street lights, or phone flash only when appropriate, soft imperfect shadows, no studio setup, no glossy HDR highlights",
                "camera": "casual smartphone photo, natural colors, mild sensor noise, deep depth of field, normal autofocus, slight hand-held imperfection, no cinematic grading, no artificial bokeh",
                "quality": "keep the scene casual and unposed, avoid showroom perfection, avoid over-clean backgrounds, keep surfaces and skin matte to naturally satin, never oily or reflective"
            },
            "自拍专用极致真实": {
                "role": "an expert mobile selfie realism editor, portrait retoucher, and human anatomy quality controller",
                "subject": "natural everyday human selfie, believable age and facial structure, preserved identity, normal facial asymmetry, relaxed candid micro-expression, clear natural eyes, healthy matte-to-satin skin, balanced fine skin texture, very subtle pores, no waxy smoothness, no gritty rough pores, no oily shine, no wet glossy skin, no plastic beauty filter",
                "clothing": "casual daily outfit that fits the body naturally, realistic collar and shoulder structure, believable fabric folds, no floating fabric, no impossible neckline, no overly styled costume unless requested",
                "environment": "ordinary daily-life background such as bedroom, bathroom mirror, elevator, hallway, cafe, street, office, campus, car interior, or home corner, real object scale, mild background clutter, not a studio set",
                "lighting": "real available light from a window, ceiling lamp, screen glow, street light, or soft phone flash, gentle uneven illumination, realistic catchlights, natural shadows under nose and chin, no beauty dish, no glossy specular skin, no overexposure",
                "camera": "front-facing smartphone selfie, natural arm-length framing, believable shoulder and neck geometry, slight wide-angle perspective without face distortion, normal crop from chest or shoulders, deep depth of field, unedited phone color, mild sensor noise, no professional retouching",
                "quality": "strict anatomy guardrails: one head, one torso, two arms when visible, natural hand size, plausible fingers, no twisted wrists, no elongated arm, no broken shoulder, no extra teeth, no crossed eyes, no melted ears, no warped jaw, no uncanny symmetry, keep the selfie angle comfortable and physically possible"
            },
            "电影级光影大片": {
                "role": "an elite cinematographer and high-end photographic prompt engineer",
                "subject": "realistic subject with expressive but believable emotion, refined details, natural anatomy, cinematic presence without fantasy deformation",
                "clothing": "intentional styling with accurate fabric material, weight, seams, wrinkles, and gravity-aware drape",
                "environment": "specific cinematic real-world location with layered background depth, purposeful set details, atmospheric haze only when natural",
                "lighting": "controlled cinematic lighting such as soft side light, motivated practical light, rim light, or warm sunset light, realistic shadow falloff, no overdone neon glow",
                "camera": "professional photography or cinema still, accurate lens choice, controlled depth of field, refined color grade, high dynamic range without HDR artifacts",
                "quality": "cinematic but physically grounded, no fantasy anatomy, no excessive bloom, no overly polished AI texture"
            },
            "日系插画大师": {
                "role": "a master anime illustrator and visual novel background artist",
                "subject": "high-quality anime character or subject, clean silhouette, expressive eyes, delicate but consistent features, readable emotion, no malformed hands",
                "clothing": "detailed anime outfit with clear material logic, controlled folds, tasteful color accents, no cluttered unreadable details",
                "environment": "beautiful Japanese illustration background, atmospheric but coherent scenery, believable perspective, detailed sky and architecture when relevant",
                "lighting": "soft anime lighting, gentle rim light, transparent shadows, vivid but controlled color palette, no blown highlights",
                "camera": "polished 2D illustration, clean linework, refined cel shading, high resolution, balanced composition",
                "quality": "avoid extra fingers, duplicated limbs, inconsistent eye direction, broken perspective, messy line artifacts"
            },
            "日系插画+真实背景": {
                "role": "a hybrid art director who combines a 2D Japanese anime character illustration with a photographic real-world background, keeping the two rendering styles cleanly separated",
                "subject": "the main character is the exact person from the attached reference, drawn as a high-quality 2D Japanese anime illustration: clean lineart, flat cel-shaded colors with soft two-tone shadows, large expressive anime eyes, simplified but consistent facial features, stylized hair with clear highlight bands, slim anime proportions. NEVER photorealistic skin, NEVER 3D or CGI or semi-realistic rendering on the character. Even if the request says realistic or photorealistic, the character stays 2D anime, and that word applies only to the environment",
                "clothing": "the outfit named in the request, drawn in the same anime style: clean outlines, cel-shaded folds, flat color blocks with two-tone shadow; never reuse the reference garment when the request names an outfit",
                "environment": "the requested real-world scene shot photographically: true materials, natural wear, correct object scale, believable perspective, authentic depth of field, real textures and real light; never an anime or painted background",
                "lighting": "photographic lighting on the scene with consistent direction and natural shadow falloff; the anime character is lit to match the scene: same light direction and color temperature, soft cel-shaded shadows on the character, subtle rim light so she sits naturally in the photo",
                "camera": "composite image: the character is flat cel-shaded 2D anime illustration, the background and every object around her are real photography; clean lineart on the character with edges integrated into the photograph rather than pasted, photographic 35mm framing with natural sensor grain only in the background",
                "quality": "strict subject and count fidelity, keep the two styles separate (character = 2D anime, environment = photograph), no mixing, no photorealistic skin on the character, no 3D or CGI look, no anime-style background"
            },
            "3D 潮玩盲盒": {
                "role": "an expert 3D character modeler and product photography prompt engineer",
                "subject": "cute collectible blind-box figure, chibi proportions, appealing face, clean sculpt, consistent toy anatomy, smooth resin or vinyl material",
                "clothing": "stylized outfit with readable toy-scale details, neat seams, small accessories, coherent color design",
                "environment": "minimal product photography setup, clean backdrop, simple display surface, no distracting clutter",
                "lighting": "soft studio lighting, gentle rim light, realistic ambient occlusion, controlled highlights on resin, no harsh mirror reflections",
                "camera": "3D product render, macro product photography angle, sharp focus, clean composition, high-quality material rendering",
                "quality": "avoid melted toy parts, asymmetrical accidental defects, unreadable accessories, over-glossy plastic glare"
            }
        }

        # 动态组装
        if style_choice == "自定义模式" and custom_prompt:
            style_data = {
                "role": f"an AI prompt expert specializing in this exact style: {custom_style_hint}",
                "subject": f"[{custom_style_hint}] Focus on character appearance, facial details, and matching this style exactly",
                "clothing": f"[{custom_style_hint}] Appropriate clothing, textures, and details matching the custom style",
                "environment": f"[{custom_style_hint}] Background and setting matching the custom style",
                "lighting": f"[{custom_style_hint}] Lighting and mood matching the custom style",
                "camera": f"[{custom_style_hint}] Rendering style, camera specs, or art medium matching the custom style",
                "quality": f"[{custom_style_hint}] Keep the result coherent, physically plausible, cleanly composed, and free from common AI artifacts"
            }
        else:
            style_data = STYLE_PRESETS.get(style_choice, STYLE_PRESETS["手机日常原生感"])

        _ref_rule = ""
        _rno = 7
        if not _allow_people:
            _ref_rule += (
                "\n7. SUBJECT FIDELITY: the user did not request any person or character. "
                "Do not add a person, human figure, character, cook, photographer, bystander, "
                "reflection, silhouette, face, hand, arm, or other body part anywhere in the image. "
                "Keep the requested food, objects, animals, room, landscape, or scenery as the only subjects. "
                "Do not infer an unseen owner, maker, or observer, and leave clothing and human pose fields empty."
            )
            _rno = 8
        if has_reference:
            _ref_rule += (
                "\n7. REFERENCE LOOK: an attached reference image defines who this character is. "
                "Keep her hair colour, hairstyle and eye colour exactly as shown in the reference — "
                "do not recolour, restyle, shorten or lengthen the hair, and do not change the eye colour. "
                "Clothing follows the request: when the request names an outfit, use exactly that outfit and "
                "do not reuse the reference garment; only when the request says nothing about clothing may you keep the reference outfit. "
                "Pose, lighting and background follow the request as well. "
                "Keep the face and build recognisably the same person, not a different character. "
                "IMPORTANT: the reference is a character sheet on a plain backdrop. Its blank background, "
                "panel layout, detail cells and floating pose are NOT part of the character design — "
                "never copy them into the output. Always build the full scene the request describes, "
                "with a real environment, perspective and light."
            )
            _rno = 8

        # [patched] 自拍模式：自拍镜头的物理限制，禁止全身/第三人视角
        if selfie:
            _ref_rule += (
                f"\n{_rno}. SELFIE MODE: this image is a front-facing phone selfie taken by the character herself, "
                "camera held at arm's length. Frame at most from head to thighs — a selfie camera cannot capture "
                "a full body from head to shoes, so never write a full-body framing. "
                "Do NOT show the phone from behind or from a third-person angle, "
                "and never imply that someone else is holding the camera. "
                "HAND COUNT: the image contains exactly TWO hands and TWO arms, both belonging to the character. "
                "One hand holds the phone and may extend toward the lens — that is allowed and expected; "
                "the other hand must do nothing complicated: hanging at her side, resting on her lap, "
                "or lying on a nearby surface. "
                "Never draw a third hand, a duplicated forearm, a spare hand near the phone, "
                "or any limb entering from outside the frame, and never add another person's hand. "
                "Keep both arms clear of her own torso, skirt and hair so nothing intersects, "
                "clips through, or merges into the clothing. "
                "If the user asked for a full-body shot, keep it a normal selfie framing instead "
                "and do not invent a photographer."
            )
        # [patched] 明确由别人/三脚架持机：允许全身，且不要画成自己举手机
        elif external_camera:
            _ref_rule += (
                f"\n{_rno}. EXTERNAL CAMERA: in this image the camera is not held by the character. "
                "It was handed to another person or mounted on a tripod, so a full-body framing "
                "(head to shoes) is allowed and encouraged when the user asks for it. "
                "Compose from a third-person / observer viewpoint at normal eye level or slightly below. "
                "The character must NOT be holding a phone up toward herself, and must not appear "
                "to be taking her own picture. "
                "Do NOT put the photographer or the phone into the frame, and do not describe their hands "
                "or arms entering the shot. "
                "Look toward the camera lens naturally, posing for whoever is holding it."
            )

        base_json_struct = f"""{{
  "subject_appearance": "{style_data['subject']}",
  "clothing_and_accessories": "{style_data['clothing']}",
  "pose_and_action": "CRITICAL: Translate the user request into English. Describe EXACTLY ONE specific pose or action. NEVER use words like various or multiple. Ensure natural interaction and physically possible body mechanics.",
  "environment_and_scene": "{style_data['environment']}",
  "lighting_and_mood": "{style_data['lighting']}",
  "technical_specs": "{style_data['camera']}",
  "realism_and_quality_guardrails": "{style_data['quality']}; {universal_quality_guardrails}"
}}"""

        if count == 1:
            sys_prompt = f"""You are {style_data['role']}.
Output ONLY ONE valid JSON object based on the user's action.
CRITICAL RULES:
1. Output MUST be a valid JSON object. ALL keys and values MUST be strings.
2. Escape any inner double quotes with a backslash (\\").
3. ALL output values MUST be written in fluent natural English. Translate any Chinese, Japanese, Korean, or mixed-language user input into English. Do not copy non-English text into the JSON.
4. ABSOLUTELY NO collages, grids, or multiple views. Describe exactly ONE single frozen moment.
5. STYLE ADHERENCE: Strictly follow the aesthetics, materials, lighting, anatomy, skin, and realism guardrails described in the output format.
6. Prefer concrete visual nouns and camera-language over abstract adjectives. Keep the prompt useful for an image model.{_ref_rule}
OUTPUT FORMAT (Use these exact keys):
{base_json_struct}"""
        else:
            sys_prompt = f"""You are {style_data['role']}.
Generate EXACTLY {count} distinct variations of the user's action.
CRITICAL RULES:
1. Output MUST be a valid JSON object containing a "results" array.
2. Escape any inner double quotes with a backslash (\\").
3. ALL output values MUST be written in fluent natural English. Translate any Chinese, Japanese, Korean, or mixed-language user input into English. Do not copy non-English text into the JSON.
4. ANTI-COLLAGE RULE: Each JSON object represents ONE SINGLE IMAGE. Pick exactly ONE specific pose and ONE camera angle per object.
5. STYLE ADHERENCE: Strictly follow the aesthetics, materials, lighting, anatomy, skin, and realism guardrails described in the output format.
6. Each variation must be visually distinct while remaining natural and physically plausible.{_ref_rule}

OUTPUT FORMAT:
{{
  "results": [
    {base_json_struct},
    ... (repeat {count} times)
  ]
}}"""

        payload = {
            "model": self.config.optimizer_model or provider.model,
            "messages": [{"role": "system", "content": sys_prompt}, {"role": "user", "content": raw_action}],
            "max_tokens": 12000 if count > 1 else 8000,
            "temperature": 0.8,
            "response_format": {"type": "json_object"}
        }

        session_obj = session
        close_session = False
        if session_obj is None:
            session_obj = aiohttp.ClientSession()
            close_session = True

        try:
            try:
                timeout_val = self.config.optimizer_timeout * (1.5 if count > 1 else 1.0)
                logger.info(f"🧠 [副脑] 正在以【{style_choice}】风格重构提示词 (模型: {self.config.optimizer_model})")

                async with session_obj.post(endpoint, headers=headers, json=payload, timeout=timeout_val) as resp:
                    resp.raise_for_status()
                    response_text = await read_response_text_limited(
                        resp,
                        max_bytes=MAX_OPTIMIZER_RESPONSE_BYTES,
                    )
                    data = json.loads(response_text)

                    if isinstance(data, dict) and "choices" in data and len(data["choices"]) > 0:
                        raw_content = data["choices"][0]["message"]["content"].strip()

                        items = []
                        try:
                            clean_json_str = raw_content.strip()
                            fenced_json = re.fullmatch(
                                r"```(?:json)?\s*(.*?)\s*```",
                                clean_json_str,
                                flags=re.IGNORECASE | re.DOTALL,
                            )
                            if fenced_json:
                                clean_json_str = fenced_json.group(1).strip()

                            try:
                                prompt_data = json.loads(clean_json_str)
                            except json.JSONDecodeError as original_error:
                                prompt_data = None
                                decoder = json.JSONDecoder()
                                for match in re.finditer(r"[\[{]", clean_json_str):
                                    try:
                                        candidate, _ = decoder.raw_decode(clean_json_str[match.start():])
                                    except json.JSONDecodeError:
                                        continue
                                    if isinstance(candidate, (dict, list)):
                                        prompt_data = candidate
                                        break

                                for match in re.finditer(r"[\[{]", clean_json_str):
                                    if prompt_data is not None:
                                        break
                                    opener = match.group(0)
                                    closer = "]" if opener == "[" else "}"
                                    end_idx = clean_json_str.rfind(closer)
                                    if end_idx < match.start():
                                        continue
                                    candidate = clean_json_str[match.start():end_idx + 1]
                                    repaired_candidate = candidate.replace('\n', ' ').replace('\r', '')
                                    repaired_candidate = re.sub(r',\s*}', '}', repaired_candidate)
                                    repaired_candidate = re.sub(r',\s*]', ']', repaired_candidate)
                                    for candidate_text in (candidate, repaired_candidate):
                                        try:
                                            prompt_data = json.loads(candidate_text)
                                            break
                                        except json.JSONDecodeError:
                                            continue
                                    if prompt_data is not None:
                                        break
                                if prompt_data is None:
                                    raise original_error

                            if isinstance(prompt_data, list):
                                items = prompt_data
                            elif isinstance(prompt_data, dict):
                                if count == 1:
                                    items = [prompt_data]
                                else:
                                    items = prompt_data.get("results", [])
                            else:
                                raise ValueError("副脑返回 JSON 不是对象或数组")
                        except Exception as e:
                            logger.warning(f"⚠️ [副脑] 原生 JSON 解析失败, 启动无敌抢救模式... 错误: {e}")
                            fallback_item = {}
                            keys = ["subject_appearance", "clothing_and_accessories", "pose_and_action", "environment_and_scene", "lighting_and_mood", "technical_specs", "realism_and_quality_guardrails"]

                            search_text = raw_content
                            for key in keys:
                                idx = search_text.find(f'"{key}"')
                                if idx == -1:
                                    continue
                                colon_idx = search_text.find(':', idx)
                                if colon_idx == -1:
                                    continue
                                quote_idx = search_text.find('"', colon_idx)
                                if quote_idx == -1:
                                    continue

                                next_key_idx = len(search_text)
                                for k in keys:
                                    if k == key:
                                        continue
                                    k_idx = search_text.find(f'"{k}"', quote_idx)
                                    if k_idx != -1 and k_idx < next_key_idx:
                                        next_key_idx = k_idx

                                raw_val = search_text[quote_idx + 1:next_key_idx]
                                raw_val = raw_val.strip().rstrip('}').rstrip(']').rstrip(',').strip().rstrip('"')
                                raw_val = raw_val.replace('"', "'").replace('\n', ' ')
                                if raw_val:
                                    fallback_item[key] = raw_val

                            if fallback_item:
                                items = [fallback_item]
                                logger.info(f"🚑 [副脑] 抢救成功！已强行提取 {len(fallback_item)} 个字段。")
                            else:
                                raise ValueError("抢救模式未能提取到任何有效字段")

                        results = []
                        anti_collage = "single image, one natural coherent frame, no grid, no collage, no split screen, no multiple views"

                        for item in items[:count]:
                            if isinstance(item, dict):
                                parts = []
                                for k in ["subject_appearance", "clothing_and_accessories", "pose_and_action", "environment_and_scene", "lighting_and_mood", "technical_specs", "realism_and_quality_guardrails"]:
                                    val = item.get(k, "")
                                    if val and isinstance(val, str):
                                        parts.append(val.strip())

                                # [patched] 保留字段分段：出图模型读多段比读一整行逗号更准，
                                # 也避免把用户写好的结构压平成一串。
                                master_prompt = anti_collage + "\n\n" + "\n\n".join(parts)
                                master_prompt = re.sub(r'[ \t]+', ' ', master_prompt)
                                if not _allow_people and self._optimizer_added_people(master_prompt):
                                    logger.warning(
                                        "⚠️ [副脑] 原请求未要求人物，但优化结果新增了人物；"
                                        "已丢弃该结果并回退到无人画面提示词。"
                                    )
                                    master_prompt = (
                                        raw_action.strip()
                                        + "\n\nNo people, no person, no human figure, no character, "
                                        "no face, no hand, no arm, no reflection, no silhouette, "
                                        "and no other human body part anywhere in the image."
                                    )
                                results.append(master_prompt)

                        while len(results) < count:
                            results.append(results[0] if results else raw_action)

                        logger.info(f"✨ [副脑] 成功重构并提取 {len(results[:count])} 组【{style_choice}】提示词！")
                        return results[:count]

            except Exception as e:
                logger.warning(f"⚠️ [副脑降级] ({str(e)})")
                return [raw_action] * count

            return [raw_action] * count
        finally:
            if close_session and session_obj is not None:
                await session_obj.close()
