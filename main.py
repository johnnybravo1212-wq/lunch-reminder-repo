import os
import json
import requests
import random
import logging
import re
import time
from datetime import datetime, timedelta, date
from urllib.parse import urlencode
import calendar

# --- ZMĚNA: Nový import pro svátky ---
import holidays

from bs4 import BeautifulSoup
from flask import Flask, request, jsonify, render_template, render_template_string, abort, redirect, url_for
from duckduckgo_search import DDGS
from googletrans import Translator
import google.generativeai as genai

import firebase_admin
from firebase_admin import credentials, firestore, auth
from slack_sdk.signature import SignatureVerifier

import lunchdrive as ld
import reminder_rules as rr

# --- INITIALIZATION ---
app = Flask(__name__)
app.logger.setLevel(logging.INFO)
try:
    firebase_admin.initialize_app()
except Exception as e:
    app.logger.warning(f"Firebase already initialized or failed: {e}")
db = firestore.client()

# --- CONFIGURATION ---
SLACK_BOT_TOKEN = os.environ.get("SLACK_BOT_TOKEN")
SLACK_SIGNING_SECRET = os.environ.get("SLACK_SIGNING_SECRET")
SLACK_CLIENT_ID = os.environ.get("SLACK_CLIENT_ID")
SLACK_CLIENT_SECRET = os.environ.get("SLACK_CLIENT_SECRET")
BASE_URL = os.environ.get("BASE_URL")
LUNCHDRIVE_URL = os.environ.get("LUNCHDRIVE_URL", "https://lunchdrive.cz/cs/order/userBulkCreate")
LUNCHDRIVE_SUBSIDY = float(os.environ.get("LUNCHDRIVE_SUBSIDY", 115))  # what the firm pays per day, shown as "doplatíš X Kč"
MAX_DAYS_IN_REMINDER = 3  # keeps a reminder under Slack's 50-block limit
# When to remind (send hours, nudge, weekends) lives in reminder_rules.py
ADMIN_SECRET_KEY = os.environ.get("ADMIN_SECRET_KEY")
OWNER_SLACK_ID = (os.environ.get("OWNER_SLACK_ID") or "").strip() or None  # Your Slack user ID for feedback notifications (and the only user who can order via the bot)
GOOGLE_CSE_ID = os.environ.get("GOOGLE_CSE_ID")  # Google Custom Search Engine ID
GOOGLE_CSE_API_KEY = os.environ.get("GOOGLE_CSE_API_KEY")  # Google API Key
UNSPLASH_ACCESS_KEY = os.environ.get("UNSPLASH_ACCESS_KEY")  # Unsplash Access Key
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")  # Google Gemini API Key
IMAGE_SEARCH_PROVIDER = os.environ.get("IMAGE_SEARCH_PROVIDER", "google").lower()  # unsplash, google, or duckduckgo
USE_AI_VALIDATION = os.environ.get("USE_AI_VALIDATION", "false").lower() == "true"  # Use Gemini to validate images
ENABLE_IMAGES = os.environ.get("ENABLE_IMAGES", "false").lower() == "true"  # Enable/disable images completely

# Initialize Google Translator
translator = Translator()

# Initialize Gemini AI (optional)
gemini_model = None
if GEMINI_API_KEY:
    try:
        genai.configure(api_key=GEMINI_API_KEY)
        gemini_model = genai.GenerativeModel('gemini-1.5-flash')
        app.logger.info("Gemini AI initialized successfully")
    except Exception as e:
        app.logger.warning(f"Failed to initialize Gemini: {e}")

# --- ZMĚNA: Vytvoření instance českých svátků ---
cz_holidays = holidays.CZ()

# --- EMOJIS & IMAGES ---
URGENT_EMOJIS = ["🚨", "🔥", "⏰", "🍔", "🏃‍♂️", "💨", "‼️", "🐸"]
PEPE_IMAGES = ["https://i.imgur.com/XoF6m62.png", "https://i.imgur.com/sBq2pPT.png", "https://i.imgur.com/2OFa0s8.png"]

# --- RATING REACTIONS ---
RATING_REACTIONS = {
    'high': [  # 80-100%
        "Parádní volba! Minule {rating}% 🌟",
        "Tohle ti chutnalo! ({rating}%) 😋",
        "Tvůj favorit! Minule {rating}% ⭐",
        "Safe bet! Minule {rating}% 👍"
    ],
    'medium': [  # 50-79%
        "Bylo to OK ({rating}%). Zkusíš znovu? 🤔",
        "Ujde to... Minule {rating}% 😐",
        "Průměr ({rating}%). Možná tentokrát bude lepší? 🤷",
    ],
    'low': [  # 0-49%
        "Minule jen {rating}%... Jsi si jistý/á? 😬",
        "Tak tohle ti nechutnalo ({rating}%) 😅",
        "Odvážná volba! Minule {rating}% 🫣",
        "Dáš tomu druhou šanci? Minule {rating}% 🙈"
    ],
    'multiple': [
        "Objednáváš to už {count}x! 🔥",
        "{count}x objednáno. Fanda? 😄",
        "Toto máš rád/a! ({count}x) ❤️"
    ]
}

# --- DATABASE & HELPER FUNCTIONS ---

def get_user_settings(user_email):
    default = {'notification_frequency': 'daily', 'is_test_user': False}
    if not user_email: return default
    doc = db.collection('user_settings').document(user_email).get()
    if not doc.exists: return default
    settings = doc.to_dict()
    settings.setdefault('notification_frequency', 'daily')
    settings.setdefault('is_test_user', False)
    return settings

def save_user_settings(user_email, settings_data):
    if not user_email: return
    db.collection('user_settings').document(user_email).set(settings_data, merge=True)

def get_all_users_with_settings():
    users_with_settings = {}
    users_ref = db.collection('users').stream()
    for user in users_ref:
        user_data = user.to_dict()
        user_email = user_data.get('google_email')
        users_with_settings[user.id] = { 'user_data': user_data, 'settings': get_user_settings(user_email) }
    return users_with_settings

def save_user_order(ordered_by_id, meal_choice, order_for_date, ordered_for_id, price=125):
    order_data = {
        'ordered_by_user_id': ordered_by_id,
        'meal_description': meal_choice,
        'ordered_for_user_id': ordered_for_id,
        'order_for_date': order_for_date.strftime("%Y-%m-%d"),
        'placed_on_date': date.today().strftime("%Y-%m-%d"),
        'price': price,
        'rating': None,
        'rated_at': None
    }
    doc_id = f"{ordered_by_id}_{ordered_for_id}_{order_for_date.strftime('%Y-%m-%d')}"
    db.collection('orders').document(doc_id).set(order_data)
    db.collection('users').document(ordered_by_id).set({'snoozed_until': None}, merge=True)

def check_if_user_ordered_for_date(user_id, target_date):
    query = db.collection('orders').where('order_for_date', '==', target_date.strftime("%Y-%m-%d")).where('ordered_by_user_id', '==', user_id)
    return len(list(query.stream())) > 0

def get_user_dish_history(user_id, dish_name):
    """Get user's previous orders and ratings for a specific dish"""
    try:
        # Normalize dish name for comparison
        normalized_dish = dish_name.strip().lower()

        orders_ref = db.collection('orders').where('ordered_for_user_id', '==', user_id).stream()

        matching_orders = []
        for order in orders_ref:
            order_data = order.to_dict()
            meal_desc = order_data.get('meal_description', '').strip().lower()

            if meal_desc == normalized_dish:
                matching_orders.append({
                    'date': order_data.get('order_for_date'),
                    'rating': order_data.get('rating'),
                    'meal_description': order_data.get('meal_description')
                })

        return matching_orders
    except Exception as e:
        app.logger.error(f"Error getting dish history for {user_id}: {e}")
        return []

def save_rating(user_id, order_date, rating_value):
    """Save rating for user's order on a specific date"""
    try:
        # Find the order for this user and date
        query = db.collection('orders').where('ordered_for_user_id', '==', user_id).where('order_for_date', '==', order_date.strftime("%Y-%m-%d"))
        orders = list(query.stream())

        if orders:
            order_doc = orders[0]
            order_doc.reference.update({
                'rating': rating_value,
                'rated_at': firestore.SERVER_TIMESTAMP
            })
            app.logger.info(f"Saved rating {rating_value} for user {user_id} on {order_date}")
            return True
        else:
            app.logger.warning(f"No order found for user {user_id} on {order_date}")
            return False
    except Exception as e:
        app.logger.error(f"Error saving rating: {e}")
        return False

def get_orders_needing_ratings(target_date):
    """Get all orders for a specific date that haven't been rated yet"""
    try:
        # Get all orders for target date
        query = db.collection('orders').where('order_for_date', '==', target_date.strftime("%Y-%m-%d"))
        orders = list(query.stream())

        # Filter for unrated orders (rating is None, empty string, or missing)
        unrated = [order for order in orders if not order.to_dict().get('rating')]

        app.logger.info(f"[DEBUG] Found {len(orders)} total orders for {target_date}, {len(unrated)} need ratings")
        return unrated
    except Exception as e:
        app.logger.error(f"Error getting orders needing ratings: {e}")
        return []

def generate_dish_comment(dish_history):
    """Generate funny comment based on user's history with this dish"""
    if not dish_history:
        return None

    order_count = len(dish_history)
    rated_orders = [o for o in dish_history if o.get('rating') is not None]

    # If ordered multiple times, prioritize that
    if order_count >= 3:
        return random.choice(RATING_REACTIONS['multiple']).format(count=order_count)

    # If has rating from last time
    if rated_orders:
        last_rating = rated_orders[-1].get('rating')

        if last_rating >= 80:
            return random.choice(RATING_REACTIONS['high']).format(rating=last_rating)
        elif last_rating >= 50:
            return random.choice(RATING_REACTIONS['medium']).format(rating=last_rating)
        else:
            return random.choice(RATING_REACTIONS['low']).format(rating=last_rating)

    # Ordered before but never rated
    if order_count >= 2:
        return random.choice(RATING_REACTIONS['multiple']).format(count=order_count)

    return None

def is_user_snoozed(user_data, check_date):
    snoozed_until_str = user_data.get('snoozed_until')
    if not snoozed_until_str: return False
    try: return datetime.strptime(snoozed_until_str, "%Y-%m-%d").date() >= check_date
    except (ValueError, TypeError): return False

def save_daily_menu(menu_date, menu_items, deadline=None):
    db.collection('daily_menus').document(menu_date.strftime("%Y-%m-%d")).set({
        'menu_items': menu_items,
        'deadline': deadline.strftime("%Y-%m-%d %H:%M") if deadline else None,  # Prague time
    }, merge=True)

def get_saved_day(target_date):
    menu_doc = db.collection('daily_menus').document(target_date.strftime("%Y-%m-%d")).get()
    return menu_doc.to_dict() if menu_doc.exists else None

def get_saved_menu_for_date(target_date):
    saved = get_saved_day(target_date)
    return saved.get('menu_items', []) if saved else None

def fetch_open_days(now):
    """
    Upcoming lunch days whose mains can still be ordered, straight from LunchDrive (needs the
    owner's session cookie, see lunchdrive.py): [{date, deadline, menu_items, owner_ordered}].
    Saves each day's menu + deadline to Firestore for the order form and the order buttons.
    Returns None when LunchDrive can't be read.
    """
    if not ld.is_configured():
        app.logger.error("LunchDrive is not configured (LUNCHDRIVE_* env variables)")
        return None
    try:
        days = ld.get_days(now.date() + timedelta(days=1), now.date() + timedelta(days=7))
    except ld.LunchDriveAuthError as e:
        app.logger.error(f"LunchDrive session not accepted: {e}")
        notify_owner_cookie_expired()
        return None
    except Exception as e:
        app.logger.error(f"CRITICAL ERROR fetching the LunchDrive menu: {e}", exc_info=True)
        return None

    open_days = []
    for day in days:
        if not (day['can_order'] and day['deadline'] and day['deadline'] > now and rr.is_lunch_day(day['date'])):
            continue

        # Fetch images for each dish (if enabled)
        menu_items = []
        for dish in day['dishes']:
            if not dish['can_order']:
                continue
            if ENABLE_IMAGES:
                app.logger.info(f"[DEBUG] Searching image for: {dish['name']}")
                image_url = get_or_cache_dish_image(dish['name'])
                app.logger.info(f"[DEBUG] Image URL result: {image_url}")
            else:
                image_url = None
            menu_items.append({'lunch_id': dish['lunch_id'], 'label': dish['label'], 'name': dish['name'],
                               'price': dish['price'], 'image_url': image_url})

        save_daily_menu(day['date'], menu_items, day['deadline'])
        open_days.append({'date': day['date'], 'deadline': day['deadline'], 'menu_items': menu_items,
                          'owner_ordered': day['ordered']})

    app.logger.info(f"[DEBUG] Open lunch days: {[(rr.format_day(d['date']), rr.format_deadline(d['deadline'])) for d in open_days]}")
    return open_days

def get_saved_open_days(now, dates=None):
    """Open days from Firestore only (no LunchDrive call: fast enough for Slack's 3-second trigger_id)."""
    if not dates:
        dates = [now.date() + timedelta(days=i) for i in range(1, 8)]
    days = []
    for d in dates:
        saved = get_saved_day(d)
        if not saved or not saved.get('menu_items'):
            continue
        deadline = None
        if saved.get('deadline'):
            try:
                deadline = datetime.strptime(saved['deadline'], "%Y-%m-%d %H:%M")
            except ValueError:
                pass
        if deadline and deadline <= now:
            continue
        days.append({'date': d, 'deadline': deadline, 'menu_items': saved['menu_items']})
    return days

def calculate_workdays(year, month):
    return sum(1 for day in range(1, calendar.monthrange(year, month)[1] + 1) if date(year, month, day).weekday() < 5)

def get_user_monthly_spending(user_id, year, month):
    start = f"{year}-{month:02d}-01"
    end = f"{year}-{month:02d}-{calendar.monthrange(year, month)[1]}"
    orders_ref = db.collection('orders').where('ordered_by_user_id', '==', user_id).where('order_for_date', '>=', start).where('order_for_date', '<=', end)
    orders = list(orders_ref.stream())
    total_spent = sum(order.to_dict().get('price', 125) for order in orders)
    return total_spent, len(orders)

def get_slack_id_from_email(email):
    try:
        slack_res = requests.get("https://slack.com/api/users.lookupByEmail", headers={'Authorization': f'Bearer {SLACK_BOT_TOKEN}'}, params={'email': email})
        slack_res.raise_for_status()
        if (info := slack_res.json()).get('ok'):
            return info['user']['id']
    except Exception as e:
        app.logger.error(f"Failed to lookup user by email {email}: {e}")
    return None

def clean_dish_name_for_search(dish_name):
    """Clean dish name: remove allergens, grams, and other noise"""
    # Remove allergen numbers in parentheses: (1 3 4 7 10)
    cleaned = re.sub(r'\([0-9\s]+\)', '', dish_name)
    # Remove grams: 250g, 250 g, etc.
    cleaned = re.sub(r'\d+\s*g\b', '', cleaned)
    # Remove ml: 250ml, 250 ml, etc.
    cleaned = re.sub(r'\d+\s*ml\b', '', cleaned)
    # Remove extra whitespace
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    return cleaned

def validate_image_with_ai(image_url, dish_name):
    """Use Gemini Vision to validate if image matches the dish"""
    if not USE_AI_VALIDATION or not gemini_model:
        return True  # Skip validation if disabled

    try:
        # Download image to validate
        response = requests.get(image_url, timeout=5)
        if response.status_code != 200:
            return False

        # Prepare prompt for Gemini
        prompt = f"""Look at this image. Is this a realistic photo of "{dish_name}" food/meal?

Answer ONLY with a JSON object:
{{
  "is_match": true/false,
  "is_realistic": true/false,
  "confidence": 0-100,
  "reason": "brief explanation"
}}

Criteria:
- is_match: Does the image show {dish_name}?
- is_realistic: Is it a realistic photo (not artistic/illustration/menu)?
- confidence: How confident are you (0-100)?

Answer:"""

        # Call Gemini Vision
        image_data = response.content
        result = gemini_model.generate_content([prompt, {"mime_type": "image/jpeg", "data": image_data}])

        # Parse response
        response_text = result.text.strip()
        app.logger.info(f"[DEBUG] Gemini validation for '{dish_name}': {response_text}")

        # Try to parse JSON response
        import json
        try:
            # Extract JSON from response (might have markdown code blocks)
            if "```json" in response_text:
                response_text = response_text.split("```json")[1].split("```")[0].strip()
            elif "```" in response_text:
                response_text = response_text.split("```")[1].split("```")[0].strip()

            validation = json.loads(response_text)

            # Accept image if it's realistic and somewhat matches
            is_acceptable = validation.get('is_realistic', False) and validation.get('confidence', 0) > 40

            app.logger.info(f"[DEBUG] AI validation result: {is_acceptable} (confidence: {validation.get('confidence')}%)")
            return is_acceptable

        except:
            # If parsing fails, accept the image (fallback)
            app.logger.warning(f"Failed to parse Gemini response, accepting image by default")
            return True

    except Exception as e:
        app.logger.error(f"AI validation failed for '{dish_name}': {e}")
        return True  # Accept on error (fallback)

def translate_to_english(text):
    """Translate Czech text to English using Google Translate"""
    try:
        # Detect if already English (skip translation)
        detection = translator.detect(text)
        if detection.lang == 'en':
            app.logger.info(f"[DEBUG] Text already in English: '{text}'")
            return text

        # Translate to English
        translation = translator.translate(text, src='cs', dest='en')
        translated_text = translation.text

        app.logger.info(f"[DEBUG] Translated '{text}' → '{translated_text}'")
        return translated_text

    except Exception as e:
        app.logger.error(f"Translation failed for '{text}': {e}")
        # Fallback: return original text
        return text

def search_food_image_unsplash(dish_name):
    """Search Unsplash for food image and return first result URL"""
    try:
        if not UNSPLASH_ACCESS_KEY:
            app.logger.error("Unsplash not configured (missing ACCESS_KEY)")
            return None

        # Clean dish name before searching
        cleaned_name = clean_dish_name_for_search(dish_name)

        # Translate to English for better Unsplash results
        english_name = translate_to_english(cleaned_name)

        # Build search query - focus on restaurant/meal style photos
        search_query = f"{english_name} meal restaurant"
        app.logger.info(f"[DEBUG] Unsplash search query: '{dish_name}' → '{cleaned_name}' → '{english_name}' → '{search_query}'")

        url = "https://api.unsplash.com/search/photos"

        params = {
            'query': search_query,
            'per_page': 3,  # Get 3 results for fallback
            'orientation': 'landscape',
            'content_filter': 'high'  # Family-friendly content
        }

        headers = {
            'Authorization': f'Client-ID {UNSPLASH_ACCESS_KEY}'
        }

        response = requests.get(url, params=params, headers=headers, timeout=10)
        response.raise_for_status()
        data = response.json()

        if 'results' in data and len(data['results']) > 0:
            # Try to find a valid image URL from results
            for photo in data['results']:
                # Use "small" size (400px width - perfect for Slack, faster loading)
                image_url = photo.get('urls', {}).get('small')

                if is_valid_image_url(image_url):
                    app.logger.info(f"Found image (Unsplash) for '{dish_name}': {image_url}")
                    return image_url
                else:
                    app.logger.warning(f"Skipping invalid Unsplash result: {image_url}")

            # If no valid URL found, return None
            app.logger.warning(f"No valid image found (Unsplash) for '{dish_name}'")
            return None
        else:
            app.logger.warning(f"No image results (Unsplash) for '{dish_name}'")
            return None

    except Exception as e:
        app.logger.error(f"Error searching Unsplash for image of '{dish_name}': {e}", exc_info=True)
        return None

def search_food_image_google(dish_name):
    """Search Google Custom Search for food image and return first result URL"""
    try:
        if not GOOGLE_CSE_ID or not GOOGLE_CSE_API_KEY:
            app.logger.error("Google Custom Search not configured (missing CSE_ID or API_KEY)")
            return None

        # Clean dish name before searching
        cleaned_name = clean_dish_name_for_search(dish_name)

        # Build better search query - focus on dish photos, exclude menus
        search_query = f"{cleaned_name} recipe dish food -menu -jídelní -lístek -restaurace"
        app.logger.info(f"[DEBUG] Cleaned search query: '{dish_name}' → '{search_query}'")

        url = "https://www.googleapis.com/customsearch/v1"

        params = {
            'key': GOOGLE_CSE_API_KEY,
            'cx': GOOGLE_CSE_ID,
            'q': search_query,
            'searchType': 'image',
            'num': 3,  # Get 3 results to have fallback options
            'safe': 'active',
            'imgType': 'photo',  # Only photos, not clipart
            'fileType': 'jpg,png'  # Only common image formats
        }

        response = requests.get(url, params=params, timeout=10)
        response.raise_for_status()
        data = response.json()

        if 'items' in data and len(data['items']) > 0:
            # Try to find a valid image URL from results
            for item in data['items']:
                image_url = item.get('link')
                # Check if URL is valid and is actually an image
                if is_valid_image_url(image_url) and any(image_url.lower().endswith(ext) for ext in ['.jpg', '.jpeg', '.png', '.gif', '.webp']):
                    # Validate with AI if enabled
                    if USE_AI_VALIDATION and validate_image_with_ai(image_url, dish_name):
                        app.logger.info(f"Found AI-validated image (Google) for '{dish_name}': {image_url}")
                        return image_url
                    elif not USE_AI_VALIDATION:
                        app.logger.info(f"Found image (Google) for '{dish_name}': {image_url}")
                        return image_url
                    else:
                        app.logger.warning(f"AI rejected Google image: {image_url}")
                else:
                    app.logger.warning(f"Skipping invalid Google result: {image_url}")

            # If no valid URL found, return None
            app.logger.warning(f"No valid image found (Google) for '{dish_name}'")
            return None
        else:
            app.logger.warning(f"No image results (Google) for '{dish_name}'")
            return None

    except Exception as e:
        app.logger.error(f"Error searching Google for image of '{dish_name}': {e}", exc_info=True)
        return None

def search_food_image_duckduckgo(dish_name):
    """Search DuckDuckGo for food image and return first result URL"""
    try:
        # Clean up dish name for better search results
        search_query = f"{dish_name} jídlo food"

        # Add delay to avoid rate limiting (2-4 seconds random)
        time.sleep(random.uniform(2, 4))

        with DDGS() as ddgs:
            results = list(ddgs.images(
                keywords=search_query,
                region='cz-cs',
                safesearch='moderate',
                max_results=1
            ))

            if results and len(results) > 0:
                image_url = results[0].get('image')
                app.logger.info(f"Found image (DuckDuckGo) for '{dish_name}': {image_url}")
                return image_url
            else:
                app.logger.warning(f"No image found (DuckDuckGo) for '{dish_name}'")
                return None

    except Exception as e:
        app.logger.error(f"Error searching DuckDuckGo for image of '{dish_name}': {e}", exc_info=True)
        # If rate limited, return None instead of crashing
        return None

def search_food_image(dish_name):
    """Search for food image using configured provider with fallbacks"""
    app.logger.info(f"[DEBUG] Using image search provider: {IMAGE_SEARCH_PROVIDER}")

    # Try primary provider
    if IMAGE_SEARCH_PROVIDER == "unsplash":
        result = search_food_image_unsplash(dish_name)
        if result:
            return result
        # Fallback to Google if Unsplash fails
        app.logger.info(f"[DEBUG] Unsplash failed, trying Google fallback for '{dish_name}'")
        result = search_food_image_google(dish_name)
        if result:
            return result
        # Final fallback to DuckDuckGo
        app.logger.info(f"[DEBUG] Google failed, trying DuckDuckGo fallback for '{dish_name}'")
        return search_food_image_duckduckgo(dish_name)

    elif IMAGE_SEARCH_PROVIDER == "google":
        result = search_food_image_google(dish_name)
        if result:
            return result
        # Fallback to Unsplash
        app.logger.info(f"[DEBUG] Google failed, trying Unsplash fallback for '{dish_name}'")
        return search_food_image_unsplash(dish_name)

    else:  # duckduckgo
        return search_food_image_duckduckgo(dish_name)

def get_or_cache_dish_image(dish_name):
    """Get cached image URL or search and cache if not found"""
    if not dish_name:
        return None

    # Normalize dish name for consistent caching
    normalized_name = dish_name.strip().lower()

    # Check cache first
    try:
        cache_doc = db.collection('dish_images').document(normalized_name).get()
        if cache_doc.exists:
            cached_data = cache_doc.to_dict()
            image_url = cached_data.get('image_url')
            app.logger.info(f"[DEBUG] Using cached image for '{dish_name}': {image_url}")
            return image_url
        else:
            app.logger.info(f"[DEBUG] No cache found for '{dish_name}', will search now")
    except Exception as e:
        app.logger.error(f"Error reading image cache for '{dish_name}': {e}")

    # Not in cache, search for it
    app.logger.info(f"[DEBUG] Starting image search for '{dish_name}'")
    image_url = search_food_image(dish_name)
    app.logger.info(f"[DEBUG] Image search result for '{dish_name}': {image_url}")

    # Cache the result (even if None, to avoid repeated failed searches)
    if image_url:
        try:
            db.collection('dish_images').document(normalized_name).set({
                'image_url': image_url,
                'dish_name_original': dish_name,
                'last_updated': firestore.SERVER_TIMESTAMP
            })
            app.logger.info(f"Cached image for '{dish_name}'")
        except Exception as e:
            app.logger.error(f"Error caching image for '{dish_name}': {e}")

    return image_url

# --- SLACK API & MESSAGE BUILDING ---

def send_slack_message(payload):
    try:
        app.logger.info(f"[DEBUG] Sending Slack message to channel: {payload.get('channel')}")
        response = requests.post("https://slack.com/api/chat.postMessage", json=payload, headers={'Authorization': f'Bearer {SLACK_BOT_TOKEN}'})
        response.raise_for_status()
        response_data = response.json()

        if not response_data.get('ok'):
            app.logger.error(f"Slack API error: {response_data.get('error')} - {response_data}")
        else:
            app.logger.info(f"[DEBUG] Slack message sent successfully to {payload.get('channel')}")
    except Exception as e:
        app.logger.error(f"Error in send_slack_message: {e}", exc_info=True)

def send_ephemeral_slack_message(channel_id, user_id, text, blocks=None):
    payload = {"channel": channel_id, "user": user_id, "text": text}
    if blocks: payload["blocks"] = blocks
    try: requests.post("https://slack.com/api/chat.postEphemeral", json=payload, headers={'Authorization': f'Bearer {SLACK_BOT_TOKEN}'}).raise_for_status()
    except Exception as e: app.logger.error(f"Error in send_ephemeral_slack_message: {e}", exc_info=True)

def is_valid_image_url(url):
    """Check if URL is valid and actually accessible by making a HEAD request"""
    if not url:
        return False
    if not url.startswith(('http://', 'https://')):
        return False
    if len(url) < 10:
        return False

    # Whitelist trusted domains (skip blacklist check for these)
    whitelisted_domains = [
        'images.unsplash.com',
        'unsplash.com'
    ]

    url_lower = url.lower()
    is_whitelisted = any(domain in url_lower for domain in whitelisted_domains)

    # Blacklist domains that typically have menus/lists instead of food photos
    if not is_whitelisted:
        blacklisted_domains = [
            'lookaside.instagram.com',
            'menu',
            'jidelni',
            'listek',
            'damejidlo',
            'wolt.com',
            'bolt.eu',
            'uber',
            'lunchdrive'
        ]

        if any(domain in url_lower for domain in blacklisted_domains):
            app.logger.warning(f"Image URL from blacklisted domain: {url}")
            return False

    # Actually test if the image is downloadable
    try:
        response = requests.head(url, timeout=5, allow_redirects=True)

        # Check if request was successful
        if response.status_code != 200:
            app.logger.warning(f"Image URL returned status {response.status_code}: {url}")
            return False

        # Check Content-Type is an image
        content_type = response.headers.get('Content-Type', '').lower()
        if not any(img_type in content_type for img_type in ['image/jpeg', 'image/png', 'image/gif', 'image/webp', 'image/jpg']):
            app.logger.warning(f"Image URL has wrong Content-Type '{content_type}': {url}")
            return False

        app.logger.info(f"[DEBUG] Validated image URL successfully: {url}")
        return True

    except Exception as e:
        app.logger.warning(f"Failed to validate image URL {url}: {e}")
        return False

# --- LUNCHDRIVE ORDERING (owner only: the bot orders with the owner's LunchDrive session) ---

def can_order_via_bot(user_id):
    return bool(user_id) and user_id == OWNER_SLACK_ID and ld.is_configured()

def notify_owner_cookie_expired():
    """DM the owner (at most once a day) that the LunchDrive session cookie stopped working."""
    if not OWNER_SLACK_ID:
        return
    today_str = date.today().strftime("%Y-%m-%d")
    state_ref = db.collection('system').document('lunchdrive')
    try:
        state = state_ref.get()
        if state.exists and state.to_dict().get('cookie_alert_date') == today_str:
            return
        state_ref.set({'cookie_alert_date': today_str}, merge=True)
    except Exception as e:
        app.logger.error(f"Could not store LunchDrive alert state: {e}")
    send_slack_message({
        "channel": OWNER_SLACK_ID,
        "text": "🍪 LunchDrive session vypršela (nebo ji LunchDrive nebere). Zkopíruj z prohlížeče nové cookies do secretu LUNCHDRIVE_COOKIE, jinak se nestáhne menu a nepůjde objednávat."
    })

def user_has_order(user_id, day):
    """Ordered for that day: recorded in PepeEats, or (owner) ordered in LunchDrive, also outside the bot."""
    if check_if_user_ordered_for_date(user_id, day['date']):
        return True
    return can_order_via_bot(user_id) and day.get('owner_ordered', False)

def orders_by_day(orders):
    by_day = {}
    for o in orders:
        by_day.setdefault(o.get('lunchDate'), []).append(o)
    return by_day

def format_order_day_line(day_str, items):
    try:
        day_label = rr.format_day(datetime.strptime(day_str, "%Y-%m-%d").date())
    except (TypeError, ValueError):
        day_label = day_str
    names = ", ".join(f"{o.get('label')}: {o.get('name')}" for o in items)
    pay = sum(float(o.get('price_user') or 0) for o in items)
    return f"• *{day_label}* {names} — platíš {pay:.0f} Kč"

def format_orders_text(orders, title):
    """LunchDrive order rows -> title + one line per day with what you pay."""
    by_day = orders_by_day(orders)
    return "\n".join([title] + [format_order_day_line(day_str, by_day[day_str]) for day_str in sorted(by_day)])

def build_my_orders_blocks(now, editable_dates=None):
    """
    '📋 Máš objednáno' for the owner as message blocks: one line per day, with '✏️ Upravit' (that day's
    checkboxes) on days in editable_dates (None = every day). [] when LunchDrive can't be read.
    """
    try:
        orders = ld.get_my_orders(now.date() + timedelta(days=1), now.date() + timedelta(days=7))
    except Exception as e:
        app.logger.error(f"Could not read my LunchDrive orders: {e}")
        return []
    if not orders:
        return [{"type": "section", "text": {"type": "mrkdwn", "text": "📋 Zatím nemáš nic objednáno."}}]
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "📋 *Máš objednáno:*"}}]
    by_day = orders_by_day(orders)
    for day_str in sorted(by_day):
        section = {"type": "section", "text": {"type": "mrkdwn", "text": format_order_day_line(day_str, by_day[day_str])}}
        try:
            day = datetime.strptime(day_str, "%Y-%m-%d").date()
        except (TypeError, ValueError):
            day = None
        if day and (editable_dates is None or day in editable_dates):
            section["accessory"] = {"type": "button", "text": {"type": "plain_text", "text": "✏️ Upravit", "emoji": True},
                                    "action_id": f"ld_open_day_edit_{day_str}", "value": day_str}
        blocks.append(section)
    return blocks

def resolve_modal_choice(value, fallback_date):
    """Order-form value 'YYYY-MM-DD|lunch_id' (older menus: 'YYYY-MM-DD|dish name') -> (date, dish name, price)."""
    meal_date, key = fallback_date, value
    if "|" in value:
        date_str, rest = value.split("|", 1)
        try:
            meal_date, key = datetime.strptime(date_str, "%Y-%m-%d").date(), rest
        except ValueError:
            pass
    for item in get_saved_menu_for_date(meal_date) or []:
        if isinstance(item, dict) and (str(item.get('lunch_id')) == key or item.get('name') == key):
            return meal_date, item.get('name', key), item.get('price') or 125
    return meal_date, key, 125

def format_dish_text(item, dish_name):
    if not isinstance(item, dict):
        return f"• *{dish_name}*"
    dish_text = f"• {item['label']}: *{dish_name}*" if item.get('label') else f"• *{dish_name}*"
    price = item.get('price')
    if price:
        dish_text += f" — {price:.0f} Kč"
        extra = price - LUNCHDRIVE_SUBSIDY
        if extra > 0:
            dish_text += f" (doplatíš {extra:.0f} Kč)"
    return dish_text

def handle_lunchdrive_action(action_id, value, user_id, channel_id):
    """The '🛒 Objednat' / 'Zrušit objednávku' buttons: a real order or cancel in LunchDrive."""
    if not can_order_via_bot(user_id):
        send_ephemeral_slack_message(channel_id, user_id, "Objednávat přes bota zatím umí jen majitel PepeEats. 🐸")
        return
    try:
        date_str, lunch_id_str = value.split("|", 1)
        order_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        lunch_id = int(lunch_id_str)
    except ValueError:
        app.logger.error(f"Bad LunchDrive button value: {value!r}")
        send_ephemeral_slack_message(channel_id, user_id, "Hmm, tomuhle tlačítku nerozumím. 😕")
        return

    menu = get_saved_menu_for_date(order_date) or []
    item = next((m for m in menu if isinstance(m, dict) and m.get('lunch_id') == lunch_id), {})
    dish_name = item.get('name') or f"jídlo {lunch_id}"
    day_str = rr.format_day(order_date)

    try:
        if action_id.startswith("ld_order_"):
            ok, msg = ld.order(order_date, lunch_id)
            if not ok:
                send_ephemeral_slack_message(channel_id, user_id, f"LunchDrive objednávku nepřijal: {msg}")
                return
            save_user_order(user_id, dish_name, order_date, user_id, price=item.get('price', 125))
            text = f"✅ Objednáno v LunchDrive na {day_str}: *{dish_name}*"
            blocks = [
                {"type": "section", "text": {"type": "mrkdwn", "text": text}},
                {"type": "actions", "elements": [
                    {"type": "button", "text": {"type": "plain_text", "text": "Zrušit objednávku"}, "style": "danger",
                     "action_id": f"ld_cancel_{lunch_id}", "value": value}
                ]}
            ]
            send_ephemeral_slack_message(channel_id, user_id, text, blocks)
        else:
            ok, msg = ld.cancel(order_date, lunch_id)
            if not ok:
                send_ephemeral_slack_message(channel_id, user_id, f"LunchDrive zrušení nepřijal: {msg}")
                return
            db.collection('orders').document(f"{user_id}_{user_id}_{order_date.strftime('%Y-%m-%d')}").delete()
            send_ephemeral_slack_message(channel_id, user_id, f"🗑️ Zrušeno v LunchDrive na {day_str}: *{dish_name}*")
    except ld.LunchDriveAuthError as e:
        app.logger.error(f"LunchDrive session not accepted: {e}")
        send_ephemeral_slack_message(channel_id, user_id, "🍪 LunchDrive session vypršela. Obnov LUNCHDRIVE_COOKIE a zkus to znovu.")
    except Exception as e:
        app.logger.error(f"LunchDrive action {action_id} failed: {e}", exc_info=True)
        send_ephemeral_slack_message(channel_id, user_id, f"Objednávka se nepovedla: {e}")

# --- '🛒 Vybrat jídlo': one day's menu with checkboxes, the owner's changes go to LunchDrive in one request ---

BASKET_GROUPS = [("soup", "🥣 Polévka"), ("main", "🍽️ Hlavní jídlo"), ("snack", "🍫 Dezerty a snacky"), ("drink", "🥤 Pití")]
CHECKBOXES_MAX = 10  # Slack's limit of options in one checkbox group

def slack_api(method, payload):
    try:
        data = requests.post(f"https://slack.com/api/{method}", json=payload,
                             headers={'Authorization': f'Bearer {SLACK_BOT_TOKEN}'}, timeout=10).json()
    except Exception as e:
        app.logger.error(f"Slack {method} failed: {e}")
        return {"ok": False, "error": str(e)}
    if not data.get("ok"):
        app.logger.error(f"Slack {method} error: {data.get('error')} {data.get('response_metadata', '')}")
    return data

def basket_group(label):
    """Menu label -> form group: P soup, D1-D12 desserts/snacks, N1-N12 drinks, the rest (A-D) mains."""
    if label == "P":
        return "soup"
    if label[1:].isdigit() and label[:1] == "N":
        return "drink"
    if label[1:].isdigit() and label[:1] == "D":
        return "snack"
    return "main"

def basket_option(dish):
    """Checkbox 'A · Vepřový steak…' with the price underneath (Slack allows 75 characters each), value = lunch id."""
    head = f"{dish['label']} · " if dish.get('label') else ""
    room = 75 - len(head)
    name = dish['name'] if len(dish['name']) <= room else dish['name'][:room - 1] + "…"
    option = {"text": {"type": "plain_text", "text": f"{head}{name}"}, "value": str(dish['lunch_id'])}
    if dish.get('price'):
        price = f"{dish['price']:.0f} Kč"
        extra = dish['price'] - LUNCHDRIVE_SUBSIDY
        if basket_group(dish.get('label', '')) == "main" and extra > 0:
            price += f" (doplatíš {extra:.0f} Kč)"
        option["description"] = {"type": "plain_text", "text": price}
    return option

def basket_info_view(text):
    return {"type": "modal", "title": {"type": "plain_text", "text": "Objednávka LunchDrive"},
            "close": {"type": "plain_text", "text": "Zavřít"},
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]}

def build_basket_view(now, only_day=None):
    """
    Checkboxes with every dish that can still be changed: for only_day, or all coming lunch days.
    What is already ordered is ticked. private_metadata keeps the ticked lunch ids per day, so the
    submit knows what was added and what was removed. None when nothing can be changed.
    """
    if only_day:
        days = ld.get_days(only_day, only_day, labels=[], with_deadlines=False)
    else:
        days = ld.get_days(now.date() + timedelta(days=1), now.date() + timedelta(days=7), labels=[], with_deadlines=False)
    blocks = [{"type": "context", "elements": [{"type": "mrkdwn", "text":
        f"Zaškrtni, co chceš. Zaškrtnuté už máš objednané, odškrtnutím to zrušíš. Pošle se do LunchDrive najednou. "
        f"Firma platí {LUNCHDRIVE_SUBSIDY:.0f} Kč na den."}]}]
    preselected = {}
    for day in days:
        if not rr.is_lunch_day(day['date']):
            continue
        changeable = [x for x in day['dishes'] if ld.is_changeable(x)]
        if not changeable:
            continue
        day_str = day['date'].strftime("%Y-%m-%d")
        preselected[day_str] = [x['lunch_id'] for x in changeable if x['ordered']]

        title = f"*🗓️ {rr.format_day(day['date'])}*"
        saved_deadline = (get_saved_day(day['date']) or {}).get('deadline')  # the mains' deadline, saved by the reminder job
        try:
            deadline = datetime.strptime(saved_deadline, "%Y-%m-%d %H:%M") if saved_deadline else None
        except ValueError:
            deadline = None
        if deadline and deadline > now:
            title += f" — uzávěrka {rr.format_deadline(deadline)}"
        blocks += [{"type": "divider"}, {"type": "section", "text": {"type": "mrkdwn", "text": title}}]
        locked = [x for x in day['dishes'] if x['ordered'] and not ld.is_changeable(x)]
        if locked:
            blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text":
                "🔒 Objednáno, už nejde změnit: " + ", ".join(f"{x['label']}: {x['name']}" for x in locked)}]})

        for group, label in BASKET_GROUPS:
            dishes = [x for x in changeable if basket_group(x['label']) == group]
            chunks = [dishes[i:i + CHECKBOXES_MAX] for i in range(0, len(dishes), CHECKBOXES_MAX)]
            for n, chunk in enumerate(chunks, 1):
                options = [basket_option(x) for x in chunk]
                element = {"type": "checkboxes", "action_id": "pick", "options": options}
                initial = [o for o, x in zip(options, chunk) if x['ordered']]
                if initial:
                    element["initial_options"] = initial
                blocks.append({"type": "input", "optional": True, "block_id": f"basket|{day_str}|{group}{n}",
                               "label": {"type": "plain_text", "text": label if n == 1 else f"{label} (další)"},
                               "element": element})

    if not preselected:
        return None
    title = f"Oběd {rr.format_day(only_day)}" if only_day else "Objednávka LunchDrive"
    return {"type": "modal", "callback_id": "ld_basket",
            "title": {"type": "plain_text", "text": title[:24]},
            "submit": {"type": "plain_text", "text": "Odeslat do LunchDrive"},
            "close": {"type": "plain_text", "text": "Zavřít"},
            "private_metadata": json.dumps({"days": preselected}),
            "blocks": blocks}

def open_basket_modal(trigger_id, user_id, channel_id, only_day=None):
    if not can_order_via_bot(user_id):
        send_ephemeral_slack_message(channel_id, user_id, "Objednávat přes bota zatím umí jen majitel PepeEats. 🐸")
        return
    # Slack's trigger_id is valid for 3 seconds: open a placeholder right away, fill it once LunchDrive answers
    opened = slack_api("views.open", {"trigger_id": trigger_id, "view": basket_info_view("⏳ Načítám menu z LunchDrive…")})
    if not opened.get("ok"):
        send_ephemeral_slack_message(channel_id, user_id, f"Nepodařilo se otevřít okno: `{opened.get('error')}`")
        return
    try:
        nothing = "Na tenhle den už nejde nic objednat ani změnit (po uzávěrce). 🙁" if only_day else \
            "Teď se nedá nic objednat (po uzávěrce, nebo ještě není menu). 🙁"
        view = build_basket_view(rr.now_prague(), only_day) or basket_info_view(nothing)
    except ld.LunchDriveAuthError as e:
        app.logger.error(f"LunchDrive session not accepted: {e}")
        notify_owner_cookie_expired()
        view = basket_info_view("🍪 LunchDrive session vypršela. Obnov LUNCHDRIVE_COOKIE a zkus to znovu.")
    except Exception as e:
        app.logger.error(f"Could not build the LunchDrive order form: {e}", exc_info=True)
        view = basket_info_view(f"Nepodařilo se načíst menu z LunchDrive: {e}")
    slack_api("views.update", {"view_id": opened["view"]["id"], "view": view})

def sync_owner_orders_to_firestore(user_id, days, orders):
    """Keep PepeEats' own order records (ratings, reminders) in line with LunchDrive for the changed days."""
    for day in days:
        day_str = day.strftime("%Y-%m-%d")
        rows = [o for o in orders if o.get('lunchDate') == day_str]
        try:
            if rows:
                description = ", ".join(f"{o.get('label')}: {o.get('name')}" for o in rows)
                save_user_order(user_id, description, day, user_id, price=sum(float(o.get('price') or 0) for o in rows))
            else:
                db.collection('orders').document(f"{user_id}_{user_id}_{day_str}").delete()
        except Exception as e:
            app.logger.error(f"Could not sync the order for {day_str} to Firestore: {e}")

def handle_basket_submission(payload, user_id):
    """'Odeslat do LunchDrive': one bulk request with everything added or removed in the form."""
    if not can_order_via_bot(user_id):
        return ("", 200)
    view = payload["view"]
    try:
        before = {d: {int(x) for x in ids} for d, ids in json.loads(view.get("private_metadata") or "{}").get("days", {}).items()}
    except (ValueError, AttributeError, TypeError):
        before = {}

    picked, block_of_day = {}, {}
    for block_id, actions in view["state"]["values"].items():
        parts = block_id.split("|")
        if len(parts) != 3 or parts[0] != "basket":
            continue
        block_of_day.setdefault(parts[1], block_id)
        for action in actions.values():
            picked.setdefault(parts[1], set()).update(int(o["value"]) for o in action.get("selected_options") or [])

    changes = {}
    for day_str in set(before) | set(picked):
        was, now_picked = before.get(day_str, set()), picked.get(day_str, set())
        items = {**{lid: 1 for lid in now_picked - was}, **{lid: 0 for lid in was - now_picked}}
        if items:
            changes[datetime.strptime(day_str, "%Y-%m-%d").date()] = items
    if not changes:
        send_slack_message({"channel": user_id, "text": "🛒 Beze změny, v LunchDrive jsem nic neměnil."})
        return ("", 200)

    def form_error(text):
        """Keep the form open and show the error under the first changed day."""
        block_id = block_of_day.get(min(changes).strftime("%Y-%m-%d"))
        if block_id:
            return jsonify({"response_action": "errors", "errors": {block_id: text[:300]}})
        send_slack_message({"channel": user_id, "text": text})
        return ("", 200)

    try:
        ok, msg, orders = ld.place_order(changes)
    except ld.LunchDriveAuthError as e:
        app.logger.error(f"LunchDrive session not accepted: {e}")
        notify_owner_cookie_expired()
        return form_error("🍪 LunchDrive session vypršela. Obnov LUNCHDRIVE_COOKIE a zkus to znovu.")
    except Exception as e:
        app.logger.error(f"Bulk LunchDrive order failed: {e}", exc_info=True)
        return form_error(f"Objednávka se nepovedla: {e}")
    if not ok and not orders:
        return form_error(f"LunchDrive objednávku nepřijal: {msg}")

    sync_owner_orders_to_firestore(user_id, changes, orders)
    added = sum(1 for items in changes.values() for qty in items.values() if qty)
    removed = sum(1 for items in changes.values() for qty in items.values() if not qty)
    head = f"✅ Odesláno do LunchDrive (přidáno {added}, zrušeno {removed})." if ok else f"⚠️ {msg}"
    summary = format_orders_text(orders, "🛒 *Teď máš objednáno:*") if orders else "Na tyhle dny teď nemáš nic objednáno."
    send_slack_message({"channel": user_id, "text": f"{head}\n{summary}"})
    return ("", 200)

def build_reminder_message_blocks(days, user_id=None, nudge=False, editable_dates=None):
    """
    days: open lunch days the user hasn't ordered yet ({date, deadline, menu_items}), sorted by date.
    editable_dates: days the owner can still change (gets '✏️ Upravit' next to an existing order).
    """
    owner = can_order_via_bot(user_id)
    settings_url = f"{BASE_URL}/settings"
    days = days[:MAX_DAYS_IN_REMINDER]

    first_deadline = min((d['deadline'] for d in days if d.get('deadline')), default=None)
    if nudge and first_deadline:
        title = f"⏰ PepeEats: Poslední šance, uzávěrka {rr.format_deadline(first_deadline)}!"
    else:
        title = f"{random.choice(URGENT_EMOJIS)} PepeEats: Objednej si oběd!"
    blocks = [{"type": "header", "text": {"type": "plain_text", "text": title, "emoji": True}}]

    # The owner's real LunchDrive orders
    if owner:
        blocks += build_my_orders_blocks(rr.now_prague(), editable_dates)
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": f"Firma přispívá {LUNCHDRIVE_SUBSIDY:.0f} Kč na den."}]})

    for day in days:
        blocks.append({"type": "divider"})
        deadline_text = f" — uzávěrka {rr.format_deadline(day['deadline'])}" if day.get('deadline') else ""
        day_header = {"type": "section", "text": {"type": "mrkdwn", "text": f"*🗓️ {rr.format_day(day['date'])}*{deadline_text}"}}
        if owner:
            # opens that day's menu with checkboxes (soup, mains, desserts, drinks), ordered in one go
            day_str = day['date'].strftime("%Y-%m-%d")
            day_header["accessory"] = {"type": "button", "text": {"type": "plain_text", "text": "🛒 Vybrat jídlo", "emoji": True},
                                       "style": "primary", "action_id": f"ld_open_day_{day_str}", "value": day_str}
        blocks.append(day_header)

        # Add each menu item with its image
        for item in day['menu_items']:
            dish_name = item.get('name', item) if isinstance(item, dict) else item
            image_url = item.get('image_url') if isinstance(item, dict) else None

            # Check user's history with this dish
            comment = None
            if user_id:
                dish_history = get_user_dish_history(user_id, dish_name)
                comment = generate_dish_comment(dish_history)

            # Build dish text with optional comment
            dish_text = format_dish_text(item, dish_name)
            if comment:
                dish_text += f"\n   _{comment}_"

            section = {
                "type": "section",
                "text": {"type": "mrkdwn", "text": dish_text}
            }
            blocks.append(section)

            # Add image ONLY if URL is valid and accessible
            if image_url and is_valid_image_url(image_url):
                try:
                    blocks.append({
                        "type": "image",
                        "image_url": image_url,
                        "alt_text": dish_name
                    })
                    app.logger.info(f"[DEBUG] Added image for '{dish_name}': {image_url}")
                except Exception as e:
                    app.logger.warning(f"Failed to add image block for '{dish_name}': {e}")
            else:
                app.logger.warning(f"[DEBUG] Skipping invalid image URL for '{dish_name}': {image_url}")

    dates_value = ",".join(d['date'].strftime("%Y-%m-%d") for d in days)
    last_date_value = max(d['date'] for d in days).strftime("%Y-%m-%d")

    # Add Pepe image and rest of the message
    blocks.extend([
        {"type": "divider"},
        {"type": "image", "image_url": random.choice(PEPE_IMAGES), "alt_text": "A wild Pepe appears"},
        {"type": "divider"},
        {"type": "actions", "elements": [
            {"type": "button", "text": {"type": "plain_text", "text": "🍽️ Objednat v LunchDrive"}, "style": "primary", "url": "lunchdrive://open", "action_id": "open_lunchdrive_app"},
            {"type": "button", "text": {"type": "plain_text", "text": "✅ Mám objednáno"}, "action_id": "open_order_modal", "value": dates_value},
            {"type": "button", "text": {"type": "plain_text", "text": "Tyhle dny neobjednávám"}, "style": "danger", "action_id": "snooze_today", "value": last_date_value},
        ]},
        {"type": "context", "elements": [
            {"type": "mrkdwn", "text": f"💻 Na PC? Objednej na <{LUNCHDRIVE_URL}|webu LunchDrive>"}
        ]},
        {"type": "actions", "elements": [
            {"type": "button", "text": {"type": "plain_text", "text": "💰 Kolik zbývá?"}, "action_id": "check_balance"},
            {"type": "button", "text": {"type": "plain_text", "text": "Chybí ti funkce?"}, "action_id": "open_feedback_modal"}
        ]},
        {"type": "context", "elements": [
            {"type": "mrkdwn", "text": f"🕒 Nevyhovuje čas? <{settings_url}|Změň si nastavení>"}
        ]}
    ])

    return blocks

def build_order_modal_view(days):
    """'Mám objednáno' form: dishes grouped by day, the option value carries the day ('YYYY-MM-DD|lunch_id')."""
    option_groups = []
    for day in days:
        options = []
        # Handle both old format (list of strings) and new format (list of dicts)
        for item in day['menu_items']:
            dish_name = item.get('name', item) if isinstance(item, dict) else item
            label = item.get('label') if isinstance(item, dict) else None
            text = f"{label}: {dish_name}" if label else dish_name
            display_text = (text[:72] + '...') if len(text) > 75 else text
            key = item.get('lunch_id') if isinstance(item, dict) and item.get('lunch_id') else dish_name
            options.append({
                "text": {"type": "plain_text", "text": display_text},
                "value": f"{day['date'].strftime('%Y-%m-%d')}|{key}"[:150]
            })
        if options:
            option_groups.append({"label": {"type": "plain_text", "text": rr.format_day(day['date'])}, "options": options})

    return {"type": "modal", "callback_id": "order_submission", "title": {"type": "plain_text", "text": "PepeEats"},
            "submit": {"type": "plain_text", "text": "Uložit"}, "close": {"type": "plain_text", "text": "Zrušit"},
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "Super! Co, na kdy a pro koho sis objednal/a?"}},
                       {"type": "input", "block_id": "meal_selection_block", "element": {"type": "static_select", "placeholder": {"type": "plain_text", "text": "Vyber den a jídlo"}, "option_groups": option_groups, "action_id": "meal_select_action"}, "label": {"type": "plain_text", "text": "Tvoje volba"}},
                       {"type": "input", "block_id": "person_selection_block", "element": {"type": "users_select", "placeholder": {"type": "plain_text", "text": "Vyber kolegu"}, "action_id": "person_select_action"}, "label": {"type": "plain_text", "text": "Objednávka je pro:"}}]}

# --- FLASK ROUTES ---

def verify_firebase_token(request):
    try: return auth.verify_id_token(request.cookies.get('session_token'))
    except Exception: return None

@app.before_request
def verify_slack_request():
    if request.path in ['/slack/interactive', '/slack/commands']:
        verifier = SignatureVerifier(SLACK_SIGNING_SECRET)
        if not verifier.is_valid_request(request.get_data(), request.headers): abort(403)

@app.route('/')
def health_check(): return redirect(url_for('settings_page'))

@app.route('/settings', methods=['GET', 'POST'])
def settings_page():
    user = verify_firebase_token(request)
    if not user: return redirect(url_for('login_page'))
    user_email = user.get('email', '')
    if not (user_email.endswith('@rohlik.cz') or user_email == 'johnnybravo1212@gmail.com'):
        return redirect(url_for('unauthorized_page'))

    slack_id = get_slack_id_from_email(user_email)
    is_subscribed = db.collection('users').document(slack_id).get().exists if slack_id else False

    if is_subscribed:
        db.collection('users').document(slack_id).set({'google_email': user_email}, merge=True)

    if request.method == 'POST':
        settings_data = {
            'notification_frequency': request.form.get('notification_frequency'),
            'is_test_user': 'is_test_user' in request.form
        }
        save_user_settings(user_email, settings_data)
        return redirect(url_for('settings_page') + '?saved=true')

    params = {'client_id': SLACK_CLIENT_ID, 'scope': 'chat:write,users:read,users:read.email', 'redirect_uri': f"{BASE_URL}/slack/oauth/callback"}
    slack_auth_url = f"https://slack.com/oauth/v2/authorize?{urlencode(params)}"
    return render_template('settings.html', user=user, settings=get_user_settings(user_email), is_subscribed=is_subscribed, slack_auth_url=slack_auth_url)

@app.route('/unauthorized')
def unauthorized_page(): return render_template('unauthorized.html'), 403

@app.route('/login')
def login_page(): return render_template('login.html')

@app.route('/logout')
def logout():
    response = redirect(url_for('login_page'))
    response.set_cookie('session_token', '', expires=0, path='/')
    return response

@app.route('/send-daily-reminder', methods=['POST'])
def trigger_daily_reminder():
    """Runs every hour. Reminds about open LunchDrive days by their deadlines (rules in reminder_rules.py)."""
    app.logger.info("!!! DYNAMIC REMINDER JOB STARTED !!!")
    now = rr.now_prague()
    app.logger.info(f"[DEBUG] Prague time: {now:%a %Y-%m-%d %H:%M}")

    open_days = fetch_open_days(now)
    if open_days is None:
        return "Could not read the LunchDrive menu.", 500
    if not open_days:
        app.logger.info("No orderable lunch days right now.")
        return "No orderable lunch days.", 200

    all_users = get_all_users_with_settings()
    if not all_users:
        app.logger.warning("No users found in database!")
        return "No users found.", 200

    app.logger.info(f"[DEBUG] Found {len(all_users)} total users in database")
    owner_status = ("in the user list" if OWNER_SLACK_ID in all_users else "NOT in the user list") if OWNER_SLACK_ID else "not set"
    app.logger.info(f"[DEBUG] OWNER_SLACK_ID {owner_status}, LunchDrive configured: {ld.is_configured()}")

    users_reminded = 0
    users_skipped = 0

    for user_id, data in all_users.items():
        user_data, settings = data['user_data'], data['settings']

        # Days this user still has to decide about
        pending = [d for d in open_days if not is_user_snoozed(user_data, d['date']) and not user_has_order(user_id, d)]
        due = [d for d in pending if rr.is_due(d['deadline'], now)]
        if settings.get('is_test_user'):
            kind = 'test' if pending else None  # test mode: every run, whenever something is open (not only when due)
        else:
            kind = rr.reminder_kind(settings, now, [d['deadline'] for d in due])

        if not kind:
            app.logger.info(f"[DEBUG] Skipping {user_id}: pending={len(pending)}, due={len(due)}, freq={settings.get('notification_frequency')}")
            users_skipped += 1
            continue

        app.logger.info(f"[DEBUG] Sending {kind} reminder to {user_id} for {[rr.format_day(d['date']) for d in pending]}")
        # Build personalized message blocks for each user
        message_blocks = build_reminder_message_blocks(pending, user_id=user_id, nudge=(kind == 'nudge'),
                                                       editable_dates={d['date'] for d in open_days})
        send_slack_message({"channel": user_id, "blocks": message_blocks, "text": "PepeEats: objednej si oběd",
                            "unfurl_links": False, "unfurl_media": False})
        users_reminded += 1

    app.logger.info(f"Job finished. Dynamic reminders sent to {users_reminded} users, skipped {users_skipped} users.")
    return f"Dynamic reminders sent to {users_reminded} users.", 200

@app.route('/send-rating-requests', methods=['POST'])
def trigger_rating_requests():
    """Send rating requests to users who ordered lunch today"""
    app.logger.info("!!! RATING REQUEST JOB STARTED !!!")

    today = date.today()

    # Don't send on weekends or holidays
    if today.weekday() >= 5 or today in cz_holidays:
        app.logger.info(f"Today is weekend or holiday. No rating requests.")
        return "Weekend or holiday - no rating requests.", 200

    # Get all orders for today that need ratings
    orders_to_rate = get_orders_needing_ratings(today)

    if not orders_to_rate:
        app.logger.info("No orders needing ratings today.")
        return "No orders needing ratings.", 200

    ratings_sent = 0

    for order_doc in orders_to_rate:
        order_data = order_doc.to_dict()
        user_id = order_data.get('ordered_for_user_id')
        meal_desc = order_data.get('meal_description', 'tvoje jídlo')

        if not user_id:
            continue

        # Build rating request message
        blocks = [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"Jak ti dnes chutnalo *{meal_desc}*? 🍽️"
                }
            },
            {
                "type": "actions",
                "block_id": f"rating_block_{today.strftime('%Y-%m-%d')}",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "💯 Vynikající"},
                        "value": "100",
                        "action_id": "rate_meal_100"
                    },
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "👍 Dobré"},
                        "value": "75",
                        "action_id": "rate_meal_75"
                    },
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "😐 Ujde"},
                        "value": "50",
                        "action_id": "rate_meal_50"
                    },
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "👎 Slabé"},
                        "value": "25",
                        "action_id": "rate_meal_25"
                    }
                ]
            }
        ]

        send_slack_message({
            "channel": user_id,
            "text": f"Jak ti dnes chutnalo {meal_desc}?",
            "blocks": blocks
        })
        ratings_sent += 1

    app.logger.info(f"Rating requests sent to {ratings_sent} users.")
    return f"Rating requests sent to {ratings_sent} users.", 200

@app.route('/slack/commands', methods=['POST'])
def slack_commands():
    """'/obed' (any time): the owner's LunchDrive order and a button per day that opens that day's checkboxes."""
    def reply(text, blocks=None):
        body = {"response_type": "ephemeral", "text": text}
        if blocks:
            body["blocks"] = blocks
        return jsonify(body)

    user_id = request.form.get('user_id')
    if not can_order_via_bot(user_id):
        return reply("Objednávat přes bota zatím umí jen majitel PepeEats. 🐸")
    now = rr.now_prague()
    try:
        days = ld.get_days(now.date() + timedelta(days=1), now.date() + timedelta(days=7), labels=[], with_deadlines=False)
    except ld.LunchDriveAuthError as e:
        app.logger.error(f"LunchDrive session not accepted: {e}")
        notify_owner_cookie_expired()
        return reply("🍪 LunchDrive session vypršela. Obnov LUNCHDRIVE_COOKIE a zkus to znovu.")
    except Exception as e:
        app.logger.error(f"/obed: could not read LunchDrive: {e}", exc_info=True)
        return reply(f"Nepodařilo se načíst menu z LunchDrive: {e}")

    open_days = [d['date'] for d in days if rr.is_lunch_day(d['date']) and any(ld.is_changeable(x) for x in d['dishes'])]
    blocks = build_my_orders_blocks(now, editable_dates=set())  # the day buttons below do the editing
    if open_days:
        blocks += [
            {"type": "section", "text": {"type": "mrkdwn", "text": "*Na který den chceš objednat nebo něco změnit?*"}},
            {"type": "actions", "elements": [
                {"type": "button", "text": {"type": "plain_text", "text": f"🛒 {rr.format_day(d)}", "emoji": True},
                 "action_id": f"ld_open_day_{d:%Y-%m-%d}", "value": d.strftime("%Y-%m-%d")} for d in open_days[:25]]},
        ]
    else:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "Teď se nedá nic objednat ani změnit (po uzávěrce, nebo ještě není menu)."}})
    return reply("Tvoje objednávka v LunchDrive", blocks)

@app.route('/slack/interactive', methods=['POST'])
def slack_interactive_endpoint():
    payload = json.loads(request.form.get("payload"))
    user_id = payload["user"]["id"]
    today = date.today()
    order_for = today + timedelta(days=3) if today.weekday() == 4 else today + timedelta(days=1)

    if payload["type"] == "view_submission":
        if payload["view"]["callback_id"] == "feedback_submission":
            feedback_text = payload["view"]["state"]["values"]["feedback_block"]["feedback_input"]["value"]
            db.collection("feedback").add({ "text": feedback_text, "user_id": user_id, "submitted_at": firestore.SERVER_TIMESTAMP })

            # Notify owner about new feedback
            if OWNER_SLACK_ID:
                notification_blocks = [
                    {
                        "type": "header",
                        "text": {
                            "type": "plain_text",
                            "text": "💬 Nový feedback od uživatele!"
                        }
                    },
                    {
                        "type": "section",
                        "text": {
                            "type": "mrkdwn",
                            "text": f"*Od:* <@{user_id}>\n*Feedback:*\n```{feedback_text}```"
                        }
                    },
                    {
                        "type": "context",
                        "elements": [
                            {
                                "type": "mrkdwn",
                                "text": f"Zobrazit všechny: <{BASE_URL}/admin?secret={ADMIN_SECRET_KEY}|Admin panel>"
                            }
                        ]
                    }
                ]

                send_slack_message({
                    "channel": OWNER_SLACK_ID,
                    "text": f"Nový feedback od {user_id}: {feedback_text}",
                    "blocks": notification_blocks
                })

            return ("", 200)

        if payload["view"]["callback_id"] == "ld_basket":
            return handle_basket_submission(payload, user_id)

        if payload["view"]["callback_id"] == "order_submission":
            values = payload["view"]["state"]["values"]
            selected_value = values["meal_selection_block"]["meal_select_action"]["selected_option"]["value"]
            selected_user_id = values["person_selection_block"]["person_select_action"]["selected_user"]
            meal_date, selected_meal, price = resolve_modal_choice(selected_value, order_for)
            save_user_order(user_id, selected_meal, meal_date, selected_user_id, price=price)
            day_str = rr.format_day(meal_date)
            send_slack_message({"channel": user_id, "text": f"Díky! Uložil jsem, že na {day_str} máš pro <@{selected_user_id}> objednáno: *{selected_meal}*"})
            if user_id != selected_user_id:
                 send_slack_message({"channel": selected_user_id, "text": f"Ahoj! Jen abys věděl/a, <@{user_id}> ti právě objednal/a na {day_str} k obědu: *{selected_meal}*"})
            return ("", 200)

    if payload["type"] == "block_actions":
        channel_id = payload["channel"]["id"]
        trigger_id = payload.get("trigger_id")
        action_id = payload["actions"][0].get("action_id")

        # Handle rating submissions
        if action_id.startswith("rate_meal_"):
            rating_value = int(action_id.split("_")[-1])

            # Save the rating
            if save_rating(user_id, today, rating_value):
                # Get reaction message based on rating
                reactions = {
                    100: ["Paráda! Těším se, že si to dáš znovu! 🌟", "Skvělá volba! 💯", "To je radost! 😋"],
                    75: ["Super! 👍", "Dobrá volba! 😊", "Jsem rád/a! ✨"],
                    50: ["Ujde to. Příště to bude lepší! 🤞", "No jo... 😐", "Snad příště víc! 🤷"],
                    25: ["Škoda... Příště zkus něco jiného! 😔", "To nebylo ono, co? 😕", "Díky za zpětnou vazbu! 🙏"]
                }
                reaction = random.choice(reactions.get(rating_value, reactions[75]))
                send_ephemeral_slack_message(channel_id, user_id, f"Díky za hodnocení! {reaction}")
            else:
                send_ephemeral_slack_message(channel_id, user_id, "Hmm, nemohl jsem uložit hodnocení. 😕")

        elif action_id.startswith(("ld_order_", "ld_cancel_")):
            handle_lunchdrive_action(action_id, payload["actions"][0].get("value", ""), user_id, channel_id)

        elif action_id.startswith(("ld_open_day", "ld_open_basket")):
            # '🛒 Vybrat jídlo' / '✏️ Upravit' carry the day; without one the form shows all open days
            try:
                only_day = datetime.strptime(payload["actions"][0].get("value") or "", "%Y-%m-%d").date()
            except ValueError:
                only_day = None
            open_basket_modal(trigger_id, user_id, channel_id, only_day)

        elif action_id == "check_balance":
            year, month = today.year, today.month
            workdays = calculate_workdays(year, month)
            total_budget = workdays * 125
            spent, count = get_user_monthly_spending(user_id, year, month)
            text = (f"*Finanční přehled pro tento měsíc:*\n"
                    f"• Měsíční rozpočet: *{total_budget} Kč* ({workdays} prac. dní)\n"
                    f"• Objednáno: *{count} jídel*\n"
                    f"• Utraceno: *{spent} Kč*\n"
                    f"• Zbývá: *{total_budget - spent} Kč*")
            send_ephemeral_slack_message(channel_id, user_id, text)
        elif action_id == "open_feedback_modal":
            feedback_modal = {
                "type": "modal",
                "callback_id": "feedback_submission",
                # --- ZMĚNA: Titulek zkrácen pod 24 znaků ---
                "title": {"type": "plain_text", "text": "Feedback pro PepeEats"},
                "submit": {"type": "plain_text", "text": "Odeslat"},
                "close": {"type": "plain_text", "text": "Zrušit"},
                "blocks": [{
                    "type": "input",
                    "block_id": "feedback_block",
                    "label": {"type": "plain_text", "text": "Co bys vylepšil/a nebo přidal/a?"},
                    "element": {
                        "type": "plain_text_input",
                        "action_id": "feedback_input",
                        "multiline": True
                    }
                }]
            }
            try:
                # Tento kód je v pořádku, není třeba ho měnit
                response = requests.post(
                    "https://slack.com/api/views.open",
                    json={"trigger_id": trigger_id, "view": feedback_modal},
                    headers={'Authorization': f'Bearer {SLACK_BOT_TOKEN}'}
                )
                response.raise_for_status()
                response_data = response.json()
                if not response_data.get("ok"):
                    app.logger.error(f"Error opening feedback modal: {response_data.get('error')}")
                    send_ephemeral_slack_message(channel_id, user_id, f"Jejda, nepodařilo se mi otevřít okno pro feedback. Chyba: `{response_data.get('error')}`")
            except requests.exceptions.RequestException as e:
                app.logger.error(f"HTTP Error opening feedback modal: {e}")
                send_ephemeral_slack_message(channel_id, user_id, "Jejda, nepodařilo se mi otevřít okno pro feedback kvůli chybě v síťové komunikaci.")
        elif action_id in ["open_order_modal", "ho_order_for_other"]:
            # the reminder's button carries its days ("YYYY-MM-DD,YYYY-MM-DD"); otherwise all open days
            dates = []
            for s in (payload["actions"][0].get("value") or "").split(","):
                try:
                    dates.append(datetime.strptime(s, "%Y-%m-%d").date())
                except ValueError:
                    pass
            days = get_saved_open_days(rr.now_prague(), dates)
            if not days: send_ephemeral_slack_message(channel_id, user_id, "Teď se nedá nic objednat (po uzávěrce, nebo ještě není menu). 🙁")
            else: requests.post("https://slack.com/api/views.open", json={"trigger_id": trigger_id, "view": build_order_modal_view(days)}, headers={'Authorization': f'Bearer {SLACK_BOT_TOKEN}'})
        elif action_id in ["snooze_today", "ho_skip_ordering"]:
            # the reminder's button carries the last day it listed
            snooze_until = payload["actions"][0].get("value") or order_for.strftime("%Y-%m-%d")
            db.collection('users').document(user_id).set({'snoozed_until': snooze_until}, merge=True)
            if action_id == "snooze_today":
                try:
                    msg = f"OK, do {rr.format_day(datetime.strptime(snooze_until, '%Y-%m-%d').date())} máš klid. 🤫"
                except ValueError:
                    msg = "OK, máš klid. 🤫"
            else:
                msg = "Jasně, pro zítřek tě přeskočím. Užij si home office! 💻"
            send_ephemeral_slack_message(channel_id, user_id, msg)
        elif action_id == "home_office_tomorrow":
            blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "Chceš i přesto objednat oběd pro někoho jiného?"}},
                      {"type": "actions", "elements": [{"type": "button", "text": {"type": "plain_text", "text": "Ano, objednám"}, "style": "primary", "action_id": "ho_order_for_other"},
                                                       {"type": "button", "text": {"type": "plain_text", "text": "Ne, přeskočit"}, "action_id": "ho_skip_ordering"}]}]
            send_ephemeral_slack_message(channel_id, user_id, "Objednávka pro někoho jiného?", blocks)
        elif action_id == "unsubscribe":
            db.collection('users').document(user_id).delete()
            send_slack_message({"channel": user_id, "text": "Je mi to líto, ale zrušil jsem ti odběr. 🐸"})

        return ("", 200)

    return ("Unhandled interaction", 200)

@app.route('/subscribe')
def subscribe():
    return redirect(url_for('settings_page'))

@app.route('/slack/oauth/callback', methods=['GET'])
def oauth_callback():
    code = request.args.get('code')
    if not code: return "OAuth failed: No code provided.", 400
    response = requests.post("https://slack.com/api/oauth.v2.access", data={'client_id': SLACK_CLIENT_ID, 'client_secret': SLACK_CLIENT_SECRET, 'code': code, 'redirect_uri': f"{BASE_URL}/slack/oauth/callback"})
    data = response.json()
    if not data.get('ok'): return f"OAuth Error: {data.get('error')}", 400
    user_id = data.get('authed_user', {}).get('id')
    if user_id:
        db.collection('users').document(user_id).set({'subscribed_at': firestore.SERVER_TIMESTAMP}, merge=True)
        return redirect(url_for('settings_page'))
    return "OAuth failed: Could not get user ID.", 500

@app.route("/open-lunchdrive")
def open_lunchdrive():
    html = """<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><meta charset="utf-8"><title>Otevřít LunchDrive…</title><style>body{font-family:system-ui,sans-serif;margin:0;padding:1.5rem;text-align:center;background-color:#f5f5f5;}.container{max-width:400px;margin:2rem auto;background:#fff;padding:2rem;border-radius:12px;box-shadow:0 4px 12px rgba(0,0,0,0.1);}h3{font-size:1.5rem;margin-top:0;}p{color:#555;}.button{display:inline-block;padding:0.8rem 1.5rem;margin:0.5rem 0.25rem;background-color:#007aff;color:white;text-decoration:none;border-radius:8px;font-weight:600;}.button.secondary{background-color:#6c757d;}.note{font-size:0.9em;color:#888;margin-top:2rem;}</style><script>(function(){var u=navigator.userAgent||"",isAndroid=/android/i.test(u),isIOS=/iphone|ipad|ipod/i.test(u),t0=Date.now(),playStore="https://play.google.com/store/apps/details?id=cz.trueapps.lunchdrive&hl=en",appStore="https://apps.apple.com/cz/app/lunchdrive/id1496245341",pkg="cz.trueapps.lunchdrive",iosScheme="lunchdrive://open",androidIntent="intent://open#Intent;scheme=lunchdrive;package="+pkg+";S.browser_fallback_url="+encodeURIComponent(playStore)+";end";function go(url){try{window.location.href=url}catch(e){}}window.addEventListener("DOMContentLoaded",function(){var manual=document.getElementById("manual");if(isAndroid){manual.href=androidIntent;go(androidIntent);setTimeout(function(){if(Date.now()-t0<2500&&document.visibilityState==="visible")go(playStore)},2500)}else if(isIOS){manual.href=iosScheme;go(iosScheme);setTimeout(function(){if(Date.now()-t0<2500&&document.visibilityState==="visible")go(appStore)},2000)}else{go(playStore)}});</script></head><body><div class="container"><h3>Pokouším se otevřít aplikaci LunchDrive…</h3><p>Pokud se aplikace neotevřela automaticky, klepni na tlačítko níže.</p><a id="manual" href="#" class="button">📱 Otevřít LunchDrive</a><br><a href="https://play.google.com/store/apps/details?id=cz.trueapps.lunchdrive&hl=en" class="button secondary">Otevřít v Play Store</a><p class="note"><b>Tip:</b> Ve Slacku klikněte na tři tečky (⋮) vpravo nahoře a zvolte "Otevřít v systémovém prohlížeči".</p></div></body></html>"""
    return render_template_string(html)

@app.route("/deeplink-lab")
def deeplink_lab():
    html = """<!doctype html>
<html>
<head>
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta charset="utf-8">
<title>Deeplink Lab</title>
<style>
body{font-family:system-ui,sans-serif;margin:0;padding:1rem;background:#f5f5f5;color:#222;}
.box{max-width:560px;margin:1rem auto;background:#fff;padding:1.25rem;border-radius:10px;box-shadow:0 2px 8px rgba(0,0,0,0.08);}
h2{margin-top:0;font-size:1.2rem;}
.row{display:flex;flex-wrap:wrap;gap:0.5rem;margin:0.5rem 0;}
.btn{flex:1 1 auto;display:block;padding:0.75rem 0.5rem;background:#007aff;color:#fff;text-decoration:none;border-radius:8px;font-weight:600;text-align:center;font-size:0.9rem;border:0;cursor:pointer;}
.btn.alt{background:#34c759;}
.btn.warn{background:#ff9500;}
.btn.gray{background:#6c757d;}
.label{font-size:0.78rem;color:#555;margin:0.5rem 0 0.15rem;font-family:monospace;word-break:break-all;}
input[type=text]{width:100%;padding:0.6rem;border:1px solid #ccc;border-radius:6px;font-family:monospace;font-size:0.85rem;box-sizing:border-box;}
.ua{font-size:0.7rem;color:#888;font-family:monospace;word-break:break-all;margin-top:1rem;}
</style>
</head>
<body>
<div class="box">
  <h2>🧪 LunchDrive Deeplink Lab</h2>
  <p style="font-size:0.9rem;color:#555;">Tap each button. Whichever one opens the LunchDrive app — that's our answer.</p>

  <div class="label">A: lunchdrive://open (iOS-style scheme)</div>
  <a class="btn" href="lunchdrive://open">A — lunchdrive://open</a>

  <div class="label">B: lunchdrive:// (no path)</div>
  <a class="btn" href="lunchdrive://">B — lunchdrive://</a>

  <div class="label">C: intent://#Intent;package=...;end (package only)</div>
  <a class="btn alt" href="intent://#Intent;package=cz.trueapps.lunchdrive;S.browser_fallback_url=https%3A%2F%2Fplay.google.com%2Fstore%2Fapps%2Fdetails%3Fid%3Dcz.trueapps.lunchdrive;end">C — intent package only</a>

  <div class="label">D: intent: action=MAIN;category=LAUNCHER</div>
  <a class="btn alt" href="intent:#Intent;action=android.intent.action.MAIN;category=android.intent.category.LAUNCHER;package=cz.trueapps.lunchdrive;S.browser_fallback_url=https%3A%2F%2Fplay.google.com%2Fstore%2Fapps%2Fdetails%3Fid%3Dcz.trueapps.lunchdrive;end">D — intent MAIN/LAUNCHER</a>

  <div class="label">E: intent with scheme=lunchdrive</div>
  <a class="btn alt" href="intent://open#Intent;scheme=lunchdrive;package=cz.trueapps.lunchdrive;S.browser_fallback_url=https%3A%2F%2Fplay.google.com%2Fstore%2Fapps%2Fdetails%3Fid%3Dcz.trueapps.lunchdrive;end">E — intent scheme=lunchdrive</a>

  <div class="label">F: https://lunchdrive.cz/cs/d/3792 (App Link test)</div>
  <a class="btn warn" href="https://lunchdrive.cz/cs/d/3792">F — https lunchdrive.cz</a>

  <div class="label">G: Play Store (sanity check — should always work)</div>
  <a class="btn gray" href="https://play.google.com/store/apps/details?id=cz.trueapps.lunchdrive">G — Play Store</a>

  <h2 style="margin-top:1.5rem;">Custom URL</h2>
  <p style="font-size:0.85rem;color:#555;">Paste anything (intent://..., scheme://..., https://...) and tap Try.</p>
  <input id="custom" type="text" placeholder="intent://...">
  <div class="row" style="margin-top:0.5rem;">
    <button class="btn" onclick="var v=document.getElementById('custom').value;if(v)window.location.href=v;">Try</button>
  </div>

  <div class="ua" id="ua"></div>
</div>
<script>document.getElementById("ua").textContent="UA: "+(navigator.userAgent||"");</script>
</body>
</html>"""
    return render_template_string(html)

@app.route('/admin', methods=['GET'])
def admin_panel():
    if request.args.get('secret') != ADMIN_SECRET_KEY: abort(403)
    users_docs = db.collection('users').stream()
    users_list = [{'id': doc.id, **doc.to_dict()} for doc in users_docs]
    today = date.today()
    orders_ref = db.collection('orders').where('order_for_date', '==', today.strftime("%Y-%m-%d"))
    orders_list = [doc.to_dict() for doc in orders_ref.stream()]
    feedback_ref = db.collection('feedback').order_by('submitted_at', direction=firestore.Query.DESCENDING).limit(20).stream()
    feedback_list = [doc.to_dict() for doc in feedback_ref]
    return render_template('admin.html', users=users_list, orders=orders_list, feedback=feedback_list, today_str=today.strftime('%Y-%m-%d'))


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()
    app.run(debug=True, host='0.0.0.0', port=int(os.environ.get('PORT', 8080)))
