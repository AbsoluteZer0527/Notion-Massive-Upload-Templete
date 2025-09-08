A python script templete that reads google keep exported Json files and massive upload them to your notion database. I used this to transfer my 700+ journals from google keep to Notion because I'm not doing this manully.

## Usage Instructions

### 1. Set up Notion Integration

- Create a new integration at https://www.notion.so/my-integrations
- Copy the token and replace `YOUR_NOTION_INTEGRATION_TOKEN_HERE`

### 2. Get Database ID

- Open your Notion database
- Copy the ID from the URL and replace `YOUR_DATABASE_ID_HERE`

### 3. Configure Paths

- Set `JSON_FILES_DIR` to your JSON files location

### 4. Customize Parsing

- Modify `parse_json_data()` function to match your JSON structure
- Update property mappings in `create_database_entry()`

## Features

- **Image Upload Support** - Optional external image hosting
- **Property Mapping** - Customizable field mappings
- **Text Chunking** - Handles large content blocks
- **Duplicate Detection** - Prevents duplicate entries
- **Rate Limiting** - Avoids API limits
- **Progress Tracking** - Clear upload status
- **Debug Logging** - Fancy debug log seemly vibe coded

## Configuration Options

### Image Upload Settings

```python
ENABLE_IMAGE_UPLOAD = True   # Set to False to skip image uploads
IMAGE_UPLOAD_SERVICE = "catbox"  # Service for image hosting
```

### Basic Configuration

```python
NOTION_TOKEN = "YOUR_NOTION_INTEGRATION_TOKEN_HERE"
DATABASE_ID = "YOUR_DATABASE_ID_HERE"
JSON_FILES_DIR = "path/to/your/json/files"
```

## Requirements

- Python 3.7+
- requests
- Pillow (PIL)

## Installation

```bash
pip install requests pillow
```

## How To Run

1. Configure your settings in the script
2. Place your JSON files in the specified directory
3. Run the script:

```bash
python notion_uploader.py
```

## Customization

The script is designed to be easily customizable for different JSON structures. Modify the `parse_json_data()` function to match your specific data format and field mappings.