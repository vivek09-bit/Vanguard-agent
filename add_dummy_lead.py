
import logging
import sys
from pathlib import Path

# Add the current directory to sys.path so we can import from bot
sys.path.append(str(Path(__file__).resolve().parent))

from bot.config import load_settings
from bot.store import Store
from bot.sheets import _ServiceAccountAuth, sync_leads

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
logger = logging.getLogger(__name__)

def main():
    try:
        settings = load_settings()
    except Exception as e:
        logger.error(f"Failed to load settings: {e}")
        return

    store = Store()
    
    # Add a dummy lead
    sender = "+919999999999"
    business_name = "Dummy Business"
    interested_in = "Test Service"
    budget = "₹10,000"
    urgency = "immediate"
    notes = "This is a dummy lead for testing Google Sheets sync."
    
    logger.info(f"Adding dummy lead for {sender}...")
    lead_id = store.save_lead(
        sender=sender,
        business_name=business_name,
        interested_in=interested_in,
        budget=budget,
        urgency=urgency,
        notes=notes
    )
    logger.info(f"Dummy lead added with ID: {lead_id}")

    # Trigger sync if configured
    if settings.google_sheets_spreadsheet_id:
        logger.info("Triggering Google Sheets sync...")
        try:
            auth = _ServiceAccountAuth(settings.google_sheets_sa_path)
            # Use the existing store instance for sync
            written = sync_leads(store, auth, settings.google_sheets_spreadsheet_id)
            if written:
                logger.info(f"Successfully synced {written} leads to Google Sheets.")
            else:
                logger.info("No leads were synced (maybe they were already synced or the API call failed silently).")
        except Exception as e:
            logger.error(f"Failed to sync to Google Sheets: {e}")
    else:
        logger.warning("Google Sheets sync not configured (missing GOOGLE_SHEETS_SPREADSHEET_ID).")
    
    # Close the store connection after all operations
    store.close()

if __name__ == "__main__":
    main()
