"""Input projection for the broker's fixed generated-mathematics worker."""
import json

QUESTION_ID = 'Request ID'
GROUND_TRUTH_KEY = None


def format_input_dict(row):
    return {'domain': 'imo_generation', 'prompt': str(row['Prompt']),
            'response_format': json.loads(row['Response Format'])}
