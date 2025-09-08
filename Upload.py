import os
import json
import requests
import time
import random
from datetime import datetime
from PIL import Image
import io

# -------------------------------
# CONFIG - REPLACE WITH YOUR VALUES
# -------------------------------
NOTION_TOKEN = "YOUR_NOTION_INTEGRATION_TOKEN_HERE"
DATABASE_ID = "YOUR_DATABASE_ID_HERE"
JSON_FILES_DIR = "path/to/your/json/files"

HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Content-Type": "application/json",
    "Notion-Version": "2022-06-28",
}

# -------------------------------
# IMAGE UPLOAD (Optional - for external hosting)
# -------------------------------
def compress_image(image_path, max_size_mb=10):
    """Compress image if it's too large"""
    try:
        file_size_mb = os.path.getsize(image_path) / (1024*1024)
        if file_size_mb <= max_size_mb:
            return open(image_path, "rb").read()
        
        with Image.open(image_path) as img:
            if img.mode != 'RGB':
                img = img.convert('RGB')
            buffer = io.BytesIO()
            img.save(buffer, format='JPEG', quality=75, optimize=True)
            return buffer.getvalue()
    except Exception as e:
        print(f"❌ Failed to compress {image_path}: {e}")
        return None

def upload_to_catbox(image_path, max_retries=3):
    """Upload image to catbox.moe (free image hosting service)"""
    for attempt in range(max_retries):
        try:
            with open(image_path, 'rb') as f:
                files = {'fileToUpload': f}
                data = {'reqtype': 'fileupload'}
                response = requests.post("https://catbox.moe/user/api.php", data=data, files=files, timeout=60)
            if response.status_code == 200 and response.text.startswith("http"):
                return response.text.strip()
            else:
                print(f"❌ Catbox upload error (attempt {attempt+1}): {response.text}")
        except Exception as e:
            print(f"❌ Upload failed (attempt {attempt+1}): {image_path} - {e}")
        time.sleep(5 + random.random() * 5)
    return None

# -------------------------------
# NOTION PAGE CREATION
# -------------------------------
def is_image_file(filename):
    """Check if file is an image"""
    return os.path.splitext(filename.lower())[1] in {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp"}

def split_text(text, limit=2000):
    """Split text into chunks ≤ limit for Notion block limits"""
    chunks = []
    start = 0
    while start < len(text):
        end = min(start + limit, len(text))
        # Try to split at the last newline before the limit
        split_at = text.rfind("\n", start, end)
        if split_at <= start:
            split_at = end  # No newline found, split at limit
        chunks.append(text[start:split_at])
        start = split_at
    return chunks

def parse_json_data(json_data):
    """
    Parse JSON data and extract relevant fields.
    CUSTOMIZE THIS FUNCTION based on your JSON structure.
    
    Expected return format:
    {
        'title': str,
        'content': str,
        'tags': list,
        'created_date': datetime or None,
        'attachments': list,
        'custom_fields': dict  # Any other fields you want to map
    }
    """
    # DEFAULT PARSING - MODIFY THIS SECTION
    title = json_data.get("title", "Untitled")
    content = json_data.get("textContent", json_data.get("content", ""))
    
    # Extract tags from labels or hashtags in content
    labels = [lbl["name"] for lbl in json_data.get("labels", []) if isinstance(lbl, dict)]
    hashtags = [word[1:] for word in content.split() if word.startswith("#")]
    tags = list(set(labels + hashtags))
    
    # Parse creation date
    created_date = None
    try:
        created = json_data.get("created", json_data.get("createdTime"))
        if created:
            if isinstance(created, (int, float)):
                created_date = datetime.fromtimestamp(created / 1000 if created > 1e10 else created)
            else:
                created_date = datetime.fromisoformat(str(created).replace('Z', '+00:00'))
    except:
        pass
    
    # Extract attachments
    attachments = json_data.get("attachments", [])
    
    # Custom fields - add your own mappings here
    custom_fields = {
        # Example: 'priority': json_data.get('priority'),
        # Example: 'category': json_data.get('category'),
    }
    
    return {
        'title': title,
        'content': content,
        'tags': tags,
        'created_date': created_date,
        'attachments': attachments,
        'custom_fields': custom_fields
    }

def create_database_entry(json_data, db_properties, existing_titles):
    """Create a new entry in the Notion database"""
    parsed_data = parse_json_data(json_data)
    title = parsed_data['title']
    
    if title in existing_titles:
        print(f"⏭ Already exists: {title}")
        return

    # Build properties based on database schema
    properties = {}
    for prop_name, prop_info in db_properties.items():
        prop_type = prop_info["type"]
        
        if prop_type == "title":
            properties[prop_name] = {"title": [{"text": {"content": title}}]}
            
        elif prop_name.lower() in ["tags", "labels"] and prop_type == "multi_select":
            if parsed_data['tags']:
                properties[prop_name] = {"multi_select": [{"name": t} for t in parsed_data['tags']]}
                
        elif prop_type == "date":
            # Try to parse title as date first, then use created_date
            date_val = None
            try:
                date_val = datetime.strptime(title, "%m/%d/%y")
            except:
                if parsed_data['created_date']:
                    date_val = parsed_data['created_date']
            
            if date_val:
                properties[prop_name] = {"date": {"start": date_val.isoformat()}}
        
        elif prop_type == "rich_text" and prop_name.lower() in ["content", "description"]:
            content = parsed_data['content'][:2000]  # Notion limit for rich_text property
            properties[prop_name] = {"rich_text": [{"text": {"content": content}}]}
        
        # Add more property mappings as needed
        # elif prop_name == "Priority" and prop_type == "select":
        #     priority = parsed_data['custom_fields'].get('priority')
        #     if priority:
        #         properties[prop_name] = {"select": {"name": priority}}

    # Build content blocks
    children = []
    content = parsed_data['content']
    
    if content:
        for chunk in split_text(content):
            children.append({
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": [{"type": "text", "text": {"content": chunk}}]}
            })

    # Handle attachments (images)
    for att in parsed_data['attachments']:
        att_file = att.get("filePath") if isinstance(att, dict) else att
        if not att_file:
            continue
            
        path = os.path.join(JSON_FILES_DIR, att_file)
        if os.path.exists(path) and is_image_file(att_file):
            # Upload to external service (optional)
            img_url = upload_to_catbox(path)
            time.sleep(3 + random.random() * 3)
            
            if img_url:
                children.append({
                    "object": "block",
                    "type": "image",
                    "image": {"type": "external", "external": {"url": img_url}}
                })
            else:
                children.append({
                    "object": "block",
                    "type": "paragraph",
                    "paragraph": {"rich_text": [{"type": "text",
                    "text": {"content": f"📎 Image upload failed: {att_file}"}}]}
                })

    # Create the page
    payload = {
        "parent": {"database_id": DATABASE_ID},
        "properties": properties,
        "children": children
    }
    
    response = requests.post("https://api.notion.com/v1/pages", headers=HEADERS, json=payload)
    
    if response.status_code == 200:
        print(f"✅ Added: {title}")
    else:
        print(f"❌ Failed {title}: {response.text}")

def get_existing_titles():
    """Get existing page titles to avoid duplicates"""
    existing_titles = set()
    start_cursor = None
    
    while True:
        url = f"https://api.notion.com/v1/databases/{DATABASE_ID}/query"
        data = {"page_size": 100}
        if start_cursor:
            data["start_cursor"] = start_cursor
            
        response = requests.post(url, headers=HEADERS, json=data)
        if response.status_code != 200:
            print(f"❌ Cannot fetch existing pages: {response.text}")
            break
            
        results = response.json().get("results", [])
        for result in results:
            # Find title property (could be "Name", "Title", or first title property)
            for prop_name, prop_data in result["properties"].items():
                if prop_data.get("type") == "title" and prop_data.get("title"):
                    title = prop_data["title"][0]["text"]["content"]
                    existing_titles.add(title)
                    break
        
        start_cursor = response.json().get("next_cursor")
        if not start_cursor:
            break
    
    return existing_titles

def get_database_properties():
    """Get database schema"""
    response = requests.get(f"https://api.notion.com/v1/databases/{DATABASE_ID}", headers=HEADERS)
    if response.status_code != 200:
        print(f"❌ Cannot access database: {response.text}")
        return None
    return response.json().get("properties", {})

# -------------------------------
# MAIN EXECUTION
# -------------------------------
def main():
    # Validate configuration
    if NOTION_TOKEN == "YOUR_NOTION_INTEGRATION_TOKEN_HERE":
        print("❌ Please set your NOTION_TOKEN in the config section")
        return
    
    if DATABASE_ID == "YOUR_DATABASE_ID_HERE":
        print("❌ Please set your DATABASE_ID in the config section")
        return
    
    if not os.path.exists(JSON_FILES_DIR):
        print(f"❌ Directory not found: {JSON_FILES_DIR}")
        return

    # Find JSON files
    json_files = [f for f in os.listdir(JSON_FILES_DIR) if f.endswith(".json")]
    if not json_files:
        print(f"❌ No JSON files found in {JSON_FILES_DIR}")
        return
    
    print(f"📁 Found {len(json_files)} JSON files")
    
    # Display image upload settings
    if ENABLE_IMAGE_UPLOAD:
        print(f"📤 Image upload: ENABLED (using {IMAGE_UPLOAD_SERVICE})")
    else:
        print("📤 Image upload: DISABLED (images will be referenced only)")

    # Get existing titles and database schema
    print("🔍 Fetching existing pages...")
    existing_titles = get_existing_titles()
    print(f"📄 Found {len(existing_titles)} existing pages")
    
    print("🔍 Fetching database schema...")
    db_properties = get_database_properties()
    if not db_properties:
        return

    # Process each JSON file
    print("🚀 Starting upload process...")
    for i, filename in enumerate(json_files, 1):
        print(f"\n[{i}/{len(json_files)}] Processing: {filename}")
        path = os.path.join(JSON_FILES_DIR, filename)
        
        try:
            with open(path, "r", encoding="utf-8") as file:
                data = json.load(file)
                create_database_entry(data, db_properties, existing_titles)
        except Exception as e:
            print(f"❌ Error processing {filename}: {e}")
        
        # Rate limiting
        time.sleep(2 + random.random() * 2)
    
    print("\n✅ Upload process completed!")

if __name__ == "__main__":
    main()