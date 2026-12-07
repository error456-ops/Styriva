import base64
import json
import logging
import re
import tempfile
from pathlib import Path

from openai import OpenAI
from PIL import Image, ImageOps

from .image_utils import local_path

logger = logging.getLogger(__name__)


class PieceStylingEngine:
    """
    Style My Piece.

    The user uploads ONE fashion item. The engine first PLANS six clearly
    different complete outfits around that exact item (one text call, saved
    on the PieceStyling row), then renders exactly ONE look per run() from
    its saved plan.

    The plan is what guarantees variety: every look is designed together,
    so no two looks can share the same main garment, footwear or palette.
    """

    NUMBER_OF_LOOKS = 6
    MAX_IMAGE_SIDE = 1536
    MAX_TEXT_INPUT = 60

    CATEGORIES = {
        "top", "bottom", "dress", "outerwear", "shoes", "bag", "scarf", "other",
    }

    # Categories the user can choose in the form that map 1:1 to ours.
    # "accessory" and "other" fall back to the vision analysis.
    USER_CATEGORY_MAP = {
        "top": "top",
        "bottom": "bottom",
        "dress": "dress",
        "outerwear": "outerwear",
        "shoes": "shoes",
    }

    PLAN_KEYS = [
        "title", "description", "outfit", "palette",
        "footwear", "accessories", "setting",
    ]

    def __init__(self, piece_styling_id):

        from .models import PieceStyling

        self.piece = PieceStyling.objects.get(id=piece_styling_id)
        self.client = OpenAI()

        # Computed once and reused.
        self._occasion_profile = None

    # ==========================================================
    # SAFE USER TEXT
    # ==========================================================

    def clean_user_text(self, value):
        """Keep short, plain text only before it goes into a prompt."""

        text = re.sub(r"[^\w\s&'\-/,.]", " ", str(value or ""), flags=re.UNICODE)
        text = re.sub(r"\s+", " ", text).strip()
        return text[: self.MAX_TEXT_INPUT]

    # ==========================================================
    # PREPARE GARMENT IMAGE
    # ==========================================================

    def prepare_image(self):

        original_path = local_path(self.piece.garment_image)

        if not original_path or not Path(original_path).is_file():
            raise FileNotFoundError(
                "Could not access the uploaded garment image."
            )

        temp_directory = tempfile.TemporaryDirectory(prefix="styriva_piece_")
        png_path = Path(temp_directory.name) / "garment.png"

        try:
            with Image.open(original_path) as image:

                # Respect phone camera rotation.
                image = ImageOps.exif_transpose(image)

                # Put transparent images on white instead of black.
                if image.mode in ("RGBA", "LA") or (
                    image.mode == "P" and "transparency" in image.info
                ):
                    image = image.convert("RGBA")
                    background = Image.new("RGB", image.size, (255, 255, 255))
                    background.paste(image, mask=image.getchannel("A"))
                    image = background
                else:
                    image = image.convert("RGB")

                # Keep the payload small.
                image.thumbnail(
                    (self.MAX_IMAGE_SIDE, self.MAX_IMAGE_SIDE),
                    Image.LANCZOS,
                )

                image.save(png_path, format="PNG")

        except Exception:
            temp_directory.cleanup()
            raise

        return temp_directory, str(png_path)

    # ==========================================================
    # ANALYZE UPLOADED ITEM
    # ==========================================================

    def analyze_garment(self, image_path):

        with open(image_path, "rb") as image_file:
            encoded_image = base64.b64encode(image_file.read()).decode("utf-8")

        response = self.client.chat.completions.create(

            model="gpt-4.1",

            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": """
Analyze the uploaded fashion item.

Identify the actual item visible in the image.
Describe only visible details. Do not invent details that cannot be seen.

"category" must be exactly one of:
top, bottom, dress, outerwear, shoes, bag, scarf, other

Return valid JSON:

{
    "category": "",
    "garment_type": "",
    "color": "",
    "pattern": "",
    "fabric": "",
    "silhouette": "",
    "details": ""
}
""",
                        },
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": "data:image/png;base64," + encoded_image
                            },
                        },
                    ],
                }
            ],

            response_format={"type": "json_object"},
            temperature=0.2,
            max_tokens=400,
            timeout=60,
        )

        raw_result = response.choices[0].message.content

        if not raw_result:
            raise RuntimeError("Garment analysis returned an empty response.")

        try:
            result = json.loads(raw_result)
        except json.JSONDecodeError as error:
            raise RuntimeError("Could not read the garment analysis.") from error

        if not isinstance(result, dict):
            raise RuntimeError("Garment analysis must return JSON.")

        return result

    # ==========================================================
    # REUSE SAVED GARMENT ANALYSIS
    # ==========================================================

    def get_garment_analysis(self, image_path):

        analysis = self.piece.garment_analysis

        if isinstance(analysis, dict) and analysis.get("garment_type"):
            logger.info("Using cached garment analysis.")
            return {k: v for k, v in analysis.items() if k != "outfit_plan"}

        logger.info("Analyzing uploaded garment for the first time.")

        analysis = self.analyze_garment(image_path)

        stored = dict(self.piece.garment_analysis or {})
        stored.update(analysis)
        self.piece.garment_analysis = stored
        self.piece.save(update_fields=["garment_analysis"])

        return analysis

    # ==========================================================
    # IDENTIFY UPLOADED ITEM CATEGORY
    # ==========================================================

    def get_garment_category(self, garment_analysis):
        """
        Priority:
        1. What the user selected in the form.
        2. The category returned by the vision analysis.
        3. Word-boundary keyword matching on the free-text garment type.
        """

        chosen = str(getattr(self.piece, "garment_type", "") or "").lower()
        if chosen in self.USER_CATEGORY_MAP:
            return self.USER_CATEGORY_MAP[chosen]

        detected = str(garment_analysis.get("category", "")).lower().strip()
        if detected in self.CATEGORIES and detected != "other":
            return detected

        text = str(garment_analysis.get("garment_type", "")).lower()
        text = text.replace("-", " ")

        def has(*words):
            return any(re.search(rf"\b{re.escape(w)}s?\b", text) for w in words)

        def exact(*words):
            return any(re.search(rf"\b{re.escape(w)}\b", text) for w in words)

        # Most specific first, so "dress pants" is a bottom and
        # "baggy jeans" is never a bag.
        if has("shoe", "sneaker", "boot", "heel", "sandal", "loafer",
               "footwear") or exact("flats"):
            return "shoes"
        if has("handbag", "bag", "purse", "tote", "clutch", "backpack"):
            return "bag"
        if has("scarf", "shawl", "stole"):
            return "scarf"
        if has("trouser", "pant", "jean", "skirt", "legging", "pantsuit") \
                or exact("shorts"):
            return "bottom"
        if has("shirt", "blouse", "t shirt", "tee", "sweater",
               "sweatshirt", "crop top", "tank top", "top", "hoodie",
               "polo", "tunic"):
            if not has("dress") or exact("dress shirt", "dress shirts"):
                return "top"
        if has("dress", "gown", "jumpsuit", "romper"):
            return "dress"
        if has("jacket", "coat", "blazer", "cardigan", "vest", "outerwear",
               "topcoat", "parka"):
            return "outerwear"

        return "other"

    # ==========================================================
    # OCCASION PROFILE (computed once)
    # ==========================================================

    def get_occasion_profile(self):

        if self._occasion_profile is not None:
            return self._occasion_profile

        selected = self.clean_user_text(self.piece.occasion)
        normalized = selected.casefold()

        profiles = {
            "casual": {
                "label": "Casual",
                "context": "a relaxed casual outing",
                "requirements": "Create a complete relaxed, wearable outfit with comfortable, coordinated clothing and footwear.",
                "avoid": "Do not make the outfit formal, bridal, black-tie or unnecessarily dressy.",
            },
            "office": {
                "label": "Office",
                "context": "a professional workplace",
                "requirements": "Create a complete polished, work-appropriate outfit with practical, professional clothing and footwear.",
                "avoid": "Avoid partywear, nightclub styling, gymwear and excessively revealing or impractical combinations.",
            },
            "party": {
                "label": "Party",
                "context": "a party or celebratory social event",
                "requirements": "Create a complete party-ready outfit with an elevated, celebratory feel.",
                "avoid": "Avoid office-uniform styling, gymwear and overly casual combinations.",
            },
            "date night": {
                "label": "Date Night",
                "context": "a date-night outing",
                "requirements": "Create a complete date-night outfit that feels polished, confident and suited to an evening out.",
                "avoid": "Avoid gymwear, office-uniform styling and costume-like pieces.",
            },
            "wedding": {
                "label": "Wedding Guest",
                "context": "attending a wedding as a guest",
                "requirements": "Create a complete wedding-guest outfit. Every garment, layer, shoe and accessory must suit a wedding guest: celebratory, polished and event-appropriate. Do not assume a specific culture, religion, season or dress code.",
                "avoid": "Do not style as everyday casualwear, gymwear or streetwear. Do not create a bridal look or costume-like styling.",
            },
            "travel": {
                "label": "Travel",
                "context": "travel and sightseeing",
                "requirements": "Create a complete travel-ready outfit balancing comfort, practicality and style, with footwear suited to moving around.",
                "avoid": "Avoid impractical footwear, restrictive styling and unnecessarily formal combinations.",
            },
            "everyday": {
                "label": "Everyday",
                "context": "everyday daily wear",
                "requirements": "Create a complete versatile everyday outfit that is comfortable and easy to wear.",
                "avoid": "Avoid formal-event, bridal or costume-like styling.",
            },
        }

        profile = profiles.get(normalized)

        if not profile and selected:
            profile = {
                "label": selected,
                "context": selected,
                "requirements": (
                    f"Create a complete outfit appropriate for {selected}. "
                    "Every garment, shoe, layer and accessory must suit this occasion."
                ),
                "avoid": "Do not introduce styling that conflicts with the selected occasion.",
            }

        if not profile:
            profile = {
                "label": "Versatile",
                "context": "a versatile general-purpose occasion",
                "requirements": "Create a complete, wearable and versatile outfit.",
                "avoid": "Avoid highly specific formal or costume styling.",
            }

        self._occasion_profile = profile
        return profile

    # ==========================================================
    # PLAN ALL SIX LOOKS (one text call, saved on the piece)
    # ==========================================================

    def plan_looks(self, garment_analysis, category):

        occasion = self.get_occasion_profile()
        preference = self.clean_user_text(self.piece.style_preference)

        if preference:
            style_rule = (
                f"All six looks must stay within the '{preference}' aesthetic, "
                "but differ clearly in the garments, footwear and palette they use."
            )
        else:
            style_rule = (
                "Use six different aesthetics, for example minimal, classic, "
                "trendy, edgy, romantic and bold."
            )

        prompt = f"""
You are a professional fashion stylist.

The user owns ONE item: {json.dumps(garment_analysis, ensure_ascii=False)}
Item category: {category}

Occasion: {occasion['label']} ({occasion['context']})
{occasion['requirements']}
{occasion['avoid']}

{style_rule}

Design SIX different complete outfits built around this exact item.
The uploaded item stays unchanged in every look. Everything else must change.

Rules:
- Every look must suit the occasion.
- No two looks may share the same main complementary garment, the same
  footwear type, or the same colour palette.
- Be concrete: name each garment with colour, fabric and cut
  (for example "cream wide-leg linen trousers").
- If the item is a dress, vary layers, shoes, bag and accessories.
- If the item is shoes, a bag or a scarf, vary the clothing around it.
- "title" is a short, attractive look name (2-4 words).
- "description" is one sentence for the customer.

Return valid JSON:
{{"looks": [{{"title": "", "description": "", "outfit": "", "palette": "", "footwear": "", "accessories": "", "setting": ""}}]}}
"""

        last_error = None

        for attempt in (1, 2):
            try:
                response = self.client.chat.completions.create(
                    model="gpt-4.1",
                    messages=[{"role": "user", "content": prompt}],
                    response_format={"type": "json_object"},
                    temperature=0.9,
                    max_tokens=1800,
                    timeout=60,
                )

                data = json.loads(response.choices[0].message.content or "{}")
                looks = data.get("looks")

                if (
                    not isinstance(looks, list)
                    or len(looks) != self.NUMBER_OF_LOOKS
                ):
                    raise RuntimeError("Could not plan the six looks.")

                cleaned = []
                for look in looks:
                    if not isinstance(look, dict) or not all(
                        str(look.get(key, "")).strip()
                        for key in self.PLAN_KEYS
                    ):
                        raise RuntimeError("Look plan was incomplete.")
                    cleaned.append(
                        {key: str(look[key]).strip() for key in self.PLAN_KEYS}
                    )

                return cleaned

            except Exception as error:
                last_error = error
                logger.warning("Look planning attempt %s failed: %s", attempt, error)

        raise RuntimeError("Could not plan the six looks.") from last_error

    def get_outfit_plan(self, garment_analysis, category):

        stored = self.piece.garment_analysis
        plan = stored.get("outfit_plan") if isinstance(stored, dict) else None

        if isinstance(plan, list) and len(plan) == self.NUMBER_OF_LOOKS:
            return plan

        plan = self.plan_looks(garment_analysis, category)

        stored = dict(self.piece.garment_analysis or {})
        stored["outfit_plan"] = plan
        self.piece.garment_analysis = stored
        self.piece.save(update_fields=["garment_analysis"])

        return plan

    # ==========================================================
    # BUILD IMAGE GENERATION PROMPT
    # ==========================================================

    def build_prompt(self, garment_analysis, category, look):

        occasion = self.get_occasion_profile()
        preference = self.clean_user_text(self.piece.style_preference)

        return f"""
Create a NEW realistic full-body fashion photograph of an adult model wearing a complete outfit.
Do not return or copy the reference photo. The reference shows only the one item the model must wear.

ITEM TO KEEP EXACTLY AS SHOWN (category: {category}):
{json.dumps(garment_analysis, ensure_ascii=False)}
Keep its colour, pattern, fabric, cut and details unchanged and clearly visible.
Do not replace, recolour or redesign it.

OUTFIT TO CREATE:
- Other garments: {look['outfit']}
- Colour palette: {look['palette']}
- Footwear: {look['footwear']}
- Accessories: {look['accessories']}
- Setting: {look['setting']}

Occasion: {occasion['label']} ({occasion['context']}). {occasion['avoid']}
Style: {preference or look['title']}

Frame the model so the uploaded item is clearly visible (full body for clothing).
Professional lighting, natural anatomy and proportions.
No text, labels, watermarks, collages or multi-panel layouts. One single photograph.
"""

    # ==========================================================
    # GENERATE ONE STYLING IMAGE
    # ==========================================================

    def generate_image(self, image_path, prompt, look_number):

        with open(image_path, "rb") as garment_file:

            response = self.client.images.edit(
                model="gpt-image-2.5-sunburst",
                image=[garment_file],
                prompt=prompt,
                size="1024x1536",
                timeout=180,
            )

        if not response.data or not response.data[0].b64_json:
            raise RuntimeError(f"Image generation failed for look {look_number}.")

        try:
            return base64.b64decode(response.data[0].b64_json)
        except Exception as error:
            raise RuntimeError(f"Could not decode image {look_number}.") from error

    # ==========================================================
    # GENERATE EXACTLY ONE LOOK PER JOB
    # ==========================================================

    def run(self):

        logger.info("Style My Piece: one look started (piece %s).", self.piece.id)

        temp_directory = None

        try:

            look_number = self.piece.next_look_number

            if look_number < 1 or look_number > self.NUMBER_OF_LOOKS:
                raise ValueError(
                    f"All {self.NUMBER_OF_LOOKS} Style My Piece looks "
                    "have already been generated."
                )

            temp_directory, image_path = self.prepare_image()

            garment_analysis = self.get_garment_analysis(image_path)
            category = self.get_garment_category(garment_analysis)

            logger.info("Uploaded item category: %s", category)

            plan = self.get_outfit_plan(garment_analysis, category)
            look = plan[look_number - 1]

            logger.info(
                "Generating look %s/%s: %s",
                look_number, self.NUMBER_OF_LOOKS, look["title"],
            )

            prompt = self.build_prompt(garment_analysis, category, look)

            generated_image = self.generate_image(
                image_path, prompt, look_number
            )

            logger.info("Look %s generated successfully.", look_number)

            # The dispatcher saves the result first and only then
            # advances next_look_number.
            return {
                "look_number": look_number,
                "title": look["title"],
                "description": look["description"],
                "render_prompt": prompt,
                "generated_image": generated_image,
            }

        finally:

            if temp_directory:
                temp_directory.cleanup()