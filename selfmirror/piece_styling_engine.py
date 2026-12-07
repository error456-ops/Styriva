
import base64
import json
import tempfile
from pathlib import Path

from openai import OpenAI
from PIL import Image

from .image_utils import local_path


class PieceStylingEngine:
    """
    Independent AI pipeline for Style My Piece.

    The user uploads ONE fashion item.
    AI creates six different ways to style that exact item.

    This engine does NOT handle Outfit Combination.
    Generates exactly ONE look per run().
    """

    NUMBER_OF_LOOKS = 6

    # These are variation strategies, NOT occasions. The selected occasion is
    # applied separately so every look remains appropriate for the user's event.
    STYLE_PRESETS = [
        {
            "title": "Classic",
            "strategy": "classic",
            "description": "A balanced, timeless complete outfit.",
        },
        {
            "title": "Elevated",
            "strategy": "elevated",
            "description": "A more polished and sophisticated complete outfit.",
        },
        {
            "title": "Layered",
            "strategy": "layered",
            "description": "A complete outfit using purposeful layers where suitable.",
        },
        {
            "title": "Minimal",
            "strategy": "minimal",
            "description": "A clean, restrained complete outfit with considered details.",
        },
        {
            "title": "Contemporary",
            "strategy": "contemporary",
            "description": "A current, fashion-forward complete outfit.",
        },
        {
            "title": "Statement",
            "strategy": "statement",
            "description": "A distinctive, expressive complete outfit.",
        },
    ]

    def __init__(self, piece_styling_id):

        from .models import PieceStyling

        self.piece = PieceStyling.objects.get(
            id=piece_styling_id
        )

        self.client = OpenAI()

    # ==========================================================
    # PREPARE GARMENT IMAGE
    # ==========================================================

    def prepare_image(self):

        original_path = local_path(
            self.piece.garment_image
        )

        if not original_path or not Path(original_path).is_file():

            raise FileNotFoundError(
                "Could not access the uploaded garment image."
            )

        temp_directory = tempfile.TemporaryDirectory(
            prefix="styriva_piece_"
        )

        png_path = (
            Path(temp_directory.name) / "garment.png"
        )

        try:

            with Image.open(original_path) as image:

                image = image.convert("RGB")

                image.save(
                    png_path,
                    format="PNG"
                )

        except Exception:

            temp_directory.cleanup()
            raise

        return temp_directory, str(png_path)

    # ==========================================================
    # ANALYZE UPLOADED ITEM
    # ==========================================================

    def analyze_garment(self, image_path):

        with open(image_path, "rb") as image_file:

            encoded_image = base64.b64encode(
                image_file.read()
            ).decode("utf-8")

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

Describe only visible details:

- Garment or item type
- Main color
- Pattern
- Fabric appearance
- Cut and silhouette
- Neckline or collar, if applicable
- Sleeves or length, if applicable
- Distinctive details

Do not invent details that cannot be seen.

Return valid JSON:

{
    "garment_type": "",
    "color": "",
    "pattern": "",
    "fabric": "",
    "silhouette": "",
    "details": ""
}
"""
                        },
                        {
                            "type": "image_url",

                            "image_url": {
                                "url": (
                                    "data:image/png;base64,"
                                    + encoded_image
                                )
                            },
                        },
                    ],
                }
            ],

            response_format={
                "type": "json_object"
            },

            temperature=0.2,

            max_tokens=400,

            timeout=60,
        )

        raw_result = (
            response.choices[0].message.content
        )

        if not raw_result:

            raise RuntimeError(
                "Garment analysis returned an empty response."
            )

        try:

            result = json.loads(raw_result)

        except json.JSONDecodeError as error:

            raise RuntimeError(
                "Could not read the garment analysis."
            ) from error

        if not isinstance(result, dict):

            raise RuntimeError(
                "Garment analysis must return JSON."
            )

        return result

    # ==========================================================
    # REUSE SAVED GARMENT ANALYSIS
    # ==========================================================

    def get_garment_analysis(self, image_path):

        analysis = self.piece.garment_analysis

        if isinstance(analysis, dict) and analysis:

            print(
                "Using cached garment analysis.",
                flush=True
            )

            return analysis

        print(
            "Analyzing uploaded garment for the first time.",
            flush=True
        )

        analysis = self.analyze_garment(
            image_path
        )

        self.piece.garment_analysis = analysis

        self.piece.save(
            update_fields=["garment_analysis"]
        )

        return analysis

    # ==========================================================
    # IDENTIFY UPLOADED ITEM CATEGORY
    # ==========================================================

    def get_garment_category(self, garment_analysis):

        garment_type = str(
            garment_analysis.get("garment_type", "")
        ).lower().replace("-", " ").strip()

        if any(word in garment_type for word in [
            "dress", "gown", "jumpsuit", "romper"
        ]):
            return "dress"

        if any(word in garment_type for word in [
            "scarf", "shawl", "stole"
        ]):
            return "scarf"

        if any(word in garment_type for word in [
            "shoe", "sneaker", "boot", "heel",
            "sandal", "footwear"
        ]):
            return "shoes"

        if any(word in garment_type for word in [
            "handbag", "bag", "purse"
        ]):
            return "bag"

        if any(word in garment_type for word in [
            "jacket", "coat", "blazer",
            "cardigan", "vest", "outerwear"
        ]):
            return "outerwear"

        if any(word in garment_type for word in [
            "trouser", "pants", "jeans",
            "skirt", "shorts", "leggings"
        ]):
            return "bottom"

        if any(word in garment_type for word in [
            "top", "shirt", "blouse", "t-shirt",
            "tee", "sweater", "sweatshirt",
            "crop top", "tank top"
        ]):
            return "top"

        return "other"

    # ==========================================================
    # GARMENT-SPECIFIC STYLING STRATEGIES
    # ==========================================================

    def get_styling_instruction(self, category, strategy):
        """Return category-aware variation guidance without overriding occasion."""

        anchor_rules = {
            "top": "Keep the exact uploaded top as the visible anchor. Build the rest of the outfit around it using a complementary bottom, suitable footwear and accessories.",
            "bottom": "Keep the exact uploaded bottom as the visible anchor. Build the rest of the outfit around it using a complementary top, suitable footwear and accessories.",
            "dress": "Keep the exact uploaded dress as the visible anchor and preserve it as one complete garment. Complete the outfit with suitable footwear, accessories and only appropriate layers.",
            "outerwear": "Keep the exact uploaded outerwear as the visible anchor and show it being worn over a complete coordinated outfit.",
            "scarf": "Keep the exact uploaded scarf unchanged and clearly visible. Style it on the model with a complete coordinated outfit; show a deliberate way of wearing or draping it.",
            "shoes": "Keep the exact uploaded shoes unchanged and clearly visible on the model. Build a complete outfit around the shoes, choosing clothing that suits the selected occasion.",
            "bag": "Keep the exact uploaded bag unchanged and clearly visible. Show it being carried naturally with a complete outfit suitable for the selected occasion.",
            "other": "Keep the exact uploaded item unchanged and clearly visible. Build a complete, coherent outfit around it, making the uploaded item the focal point.",
        }

        variation_rules = {
            "classic": "Create a balanced, timeless combination with harmonious proportions and coordinated pieces.",
            "elevated": "Create a more polished, refined combination using elevated fabrics, tailoring or finishing details where suitable.",
            "layered": "Use a visibly different and purposeful layering approach where the item and occasion allow it. Do not cover or hide the uploaded item.",
            "minimal": "Use a clean, restrained combination with a limited, coordinated palette and few accessories.",
            "contemporary": "Use a current, fashion-forward combination with modern proportions and coordinated pieces.",
            "statement": "Create a distinctive, expressive combination using a strong complementary piece or accessory while keeping the uploaded item recognizable.",
        }

        return "\n".join([
            anchor_rules.get(category, anchor_rules["other"]),
            variation_rules.get(strategy, variation_rules["classic"]),
        ])

    # ==========================================================
    # OCCASION-AWARE STYLING
    # ==========================================================

    def get_occasion_profile(self):
        """Return outfit-purpose rules for the occasion selected by the user."""

        selected = str(self.piece.occasion or "").strip()
        normalized = selected.casefold()

        profiles = {
            "casual": {
                "label": "Casual",
                "context": "a relaxed casual outing",
                "requirements": "Create a complete relaxed, wearable outfit. Use comfortable, coordinated clothing and footwear.",
                "avoid": "Do not make the outfit formal, bridal, black-tie or unnecessarily dressy.",
            },
            "office": {
                "label": "Office",
                "context": "a professional workplace",
                "requirements": "Create a complete polished, work-appropriate outfit with practical, professional clothing and footwear. Keep the styling suitable for a workplace.",
                "avoid": "Avoid partywear, nightclub styling, gymwear and excessively revealing or impractical combinations.",
            },
            "party": {
                "label": "Party",
                "context": "a party or celebratory social event",
                "requirements": "Create a complete party-ready outfit with an appropriately elevated, celebratory feel. The look should feel intentional and suitable for a social event.",
                "avoid": "Avoid office-uniform styling, gymwear and overly casual combinations unless the uploaded item or user's preference calls for them.",
            },
            "date night": {
                "label": "Date Night",
                "context": "a date-night outing",
                "requirements": "Create a complete date-night outfit that feels polished, confident and appropriate for an evening or chosen venue.",
                "avoid": "Avoid gymwear, office-uniform styling and unrelated costume-like pieces.",
            },
            "wedding": {
                "label": "Wedding Guest",
                "context": "attending a wedding as a guest",
                "requirements": "Create a complete wedding-guest-ready outfit. Every complementary garment, layer, shoe and accessory must be suitable for attending a wedding. Make the result celebratory, polished and event-appropriate, with a level of formality suitable for a wedding guest. Treat the uploaded item as the fixed foundation and elevate the rest of the outfit around it. Do not assume a specific culture, religion, season, venue or dress code when the user has not supplied one.",
                "avoid": "Do not style the result as everyday casualwear, gymwear or streetwear. Do not turn the user into a bride or create a bridal look. Avoid costume-like styling. Respect the uploaded item's identity and do not replace it.",
            },
            "travel": {
                "label": "Travel",
                "context": "travel and sightseeing",
                "requirements": "Create a complete travel-ready outfit that balances comfort, practicality and style. Use coordinated pieces and footwear suitable for moving around.",
                "avoid": "Avoid impractical footwear, restrictive styling and unnecessarily formal combinations.",
            },
            "everyday": {
                "label": "Everyday",
                "context": "everyday daily wear",
                "requirements": "Create a complete versatile everyday outfit that is comfortable, wearable and easy to style.",
                "avoid": "Avoid formal-event, bridal or costume-like styling unless the uploaded item clearly requires it.",
            },
        }

        profile = profiles.get(normalized)
        if profile:
            return profile

        if selected:
            return {
                "label": selected,
                "context": selected,
                "requirements": (
                    f"Create a complete outfit appropriate for {selected}. "
                    "Every complementary garment, shoe, layer and accessory must suit this occasion."
                ),
                "avoid": "Do not introduce styling that conflicts with the selected occasion.",
            }

        return {
            "label": "Versatile",
            "context": "a versatile general-purpose occasion",
            "requirements": "Create a complete, wearable and versatile outfit.",
            "avoid": "Avoid highly specific formal or costume styling without a selected occasion.",
        }

    def get_occasion_aware_style(self, style, occasion_profile):
        """Give each generated look a title that reflects the selected occasion."""

        updated = dict(style)
        prefix = occasion_profile["label"]
        updated["title"] = f"{prefix} · {style['title']}"
        updated["description"] = (
            f"{style['description']} Designed for {occasion_profile['context']}."
        )
        return updated

    # ==========================================================
    # BUILD IMAGE GENERATION PROMPT
    # ==========================================================

    def build_prompt(self, garment_analysis, style):

        preference = (
            str(self.piece.style_preference or "modern and fashionable").strip()
        )

        category = self.get_garment_category(garment_analysis)
        occasion = self.get_occasion_profile()

        transformation = self.get_styling_instruction(
            category,
            style["strategy"]
        )

        return f"""
You are a professional personal fashion stylist creating one complete outfit.

PRODUCT TASK — STYRIVA STYLE MY PIECE

The user owns and has uploaded ONE fashion item. Create ONE complete,
wearable outfit built AROUND that exact uploaded item.

IMPORTANT: This IS complete-outfit styling. It is not a request to generate
an unrelated outfit or replace the user's item. The uploaded item is the
fixed foundation; choose all other clothing and accessories to complete the look.

UPLOADED ITEM ANALYSIS:
{json.dumps(garment_analysis, ensure_ascii=False)}

DETECTED ITEM CATEGORY:
{category}

NON-NEGOTIABLE ORIGINAL ITEM PRESERVATION:
The reference image shows the exact item the user owns. Preserve its identity:
- Original color and pattern.
- Fabric appearance and texture.
- Shape, silhouette, cut and design.
- Neckline, sleeves, length and distinctive visible details where applicable.
Do not replace, recolor, redesign, omit or invent a substitute for it.
The uploaded item must be clearly visible in the final image.

USER'S SELECTED OCCASION — HIGHEST STYLING PRIORITY:
Occasion: {occasion['label']}
Context: {occasion['context']}
Requirements: {occasion['requirements']}
Avoid: {occasion['avoid']}

The COMPLETE outfit must be appropriate for this occasion. This applies to
EVERY complementary garment, footwear choice, outer layer, bag and accessory.
Do not include an item merely because it matches the variation strategy if it
makes the outfit unsuitable for the occasion. Occasion suitability overrides
any conflicting styling suggestion.

USER'S STYLE PREFERENCE:
{preference}
Use this preference as the aesthetic direction while keeping the outfit
appropriate for the selected occasion.

THIS LOOK'S UNIQUE VARIATION:
Title: {style['title']}
Description: {style['description']}
Specific styling direction: {transformation}

BUILD A COMPLETE OUTFIT AROUND THE UPLOADED ITEM:
- If the uploaded item is a top, choose a suitable bottom, footwear and accessories.
- If it is a bottom, choose a suitable top, footwear and accessories.
- If it is a dress, preserve the entire dress and complete it with suitable shoes,
  accessories and only appropriate layers.
- If it is outerwear, show it worn over a complete coordinated outfit.
- If it is a scarf, show it worn or draped clearly with a complete outfit.
- If it is shoes, show the exact shoes on the model and build the outfit around them.
- If it is a bag, show the exact bag carried naturally with a complete outfit.
- For any other item, keep it visible and make it the focal point of a complete look.

VARIETY REQUIREMENTS:
This image is one of six different looks for the same uploaded item and occasion.
Follow this look's unique variation direction. Make the difference visible through
complementary clothing, silhouette, layering, footwear or accessory choices as
appropriate. Do not rely only on changing tiny accessories. Do not repeat the
same complete outfit with superficial changes. Do not sacrifice occasion suitability
or the user's style preference to create variety.

PHOTOGRAPHY:
Create one premium, realistic fashion editorial photograph of an adult model
wearing the complete outfit. Use full-body framing for wearable clothing so the
uploaded item and the complete styling are visible. For shoes or bags, frame the
model so the exact uploaded item is clearly visible. Use realistic anatomy,
natural proportions, professional lighting and a tasteful setting appropriate
to the selected occasion.

OUTPUT:
One individual realistic fashion photograph.
No text, labels, watermarks, collages, six-panel layouts or comparison images.
Show the exact uploaded item in a complete outfit suitable for {occasion['context']}.
"""

    # ==========================================================
    # GENERATE ONE STYLING IMAGE
    # ==========================================================

    def generate_image(
        self,
        image_path,
        prompt,
        look_number
    ):

        with open(image_path, "rb") as garment_file:

            response = self.client.images.edit(

                model="gpt-image-2.5-sunburst",

                image=[garment_file],

                prompt=prompt,

                size="1024x1536",

                timeout=180,
            )

        if (
            not response.data
            or not response.data[0].b64_json
        ):

            raise RuntimeError(
                f"Image generation failed for look {look_number}."
            )

        try:

            image_bytes = base64.b64decode(
                response.data[0].b64_json
            )

        except Exception as error:

            raise RuntimeError(
                f"Could not decode image {look_number}."
            ) from error

        return image_bytes

    # ==========================================================
    # GENERATE EXACTLY ONE LOOK PER JOB
    # ==========================================================

    def run(self):

        print(
            "===== STYLE MY PIECE: ONE LOOK STARTED =====",
            flush=True
        )

        temp_directory = None

        try:

            # STEP 1: Get next requested look.

            look_number = self.piece.next_look_number

            if (
                look_number < 1
                or look_number > self.NUMBER_OF_LOOKS
            ):

                raise ValueError(
                    f"All {self.NUMBER_OF_LOOKS} Style My Piece looks "
                    "have already been generated."
                )

            base_style = self.STYLE_PRESETS[
                look_number - 1
            ]
            style = self.get_occasion_aware_style(
                base_style,
                self.get_occasion_profile()
            )

            # STEP 2: Prepare uploaded item.

            temp_directory, image_path = (
                self.prepare_image()
            )

            # STEP 3: Analyze or reuse saved analysis.

            garment_analysis = (
                self.get_garment_analysis(
                    image_path
                )
            )

            # STEP 4: Identify item category.

            category = self.get_garment_category(
                garment_analysis
            )

            print(
                f"Uploaded item category: {category}",
                flush=True
            )

            # STEP 5: Build transformation prompt.

            print(
                f"Generating look {look_number}/{self.NUMBER_OF_LOOKS}: "
                f"{style['title']}",
                flush=True
            )

            prompt = self.build_prompt(
                garment_analysis,
                style
            )

            # STEP 6: Generate ONE image.

            generated_image = self.generate_image(
                image_path,
                prompt,
                look_number
            )

            print(
                f"Look {look_number} generated successfully.",
                flush=True
            )

            # STEP 7: Return result.
            # The dispatcher must save the result first.
            # Increment next_look_number only after
            # the database save succeeds.

            return {
                "look_number": look_number,
                "title": style["title"],
                "description": style["description"],
                "render_prompt": prompt,
                "generated_image": generated_image,
            }

        finally:

            if temp_directory:
                temp_directory.cleanup()
