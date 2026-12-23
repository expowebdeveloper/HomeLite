#!/usr/bin/env python3
"""
Migration 014: Align properties_property_status_chk with Config.PROPERTY_STATUSES.

Adds 'Off Market' and 'Withdrawn' to the CHECK constraint so manual off-market
properties and withdrawn listings do not violate the DB constraint.
"""
import os
import sys
import logging
import psycopg2

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import Config

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")


def run_migration():
    config = Config()
    logging.info(f"Connecting to database {config.DB_NAME} at {config.DB_HOST}:{config.DB_PORT}...")
    try:
        conn = psycopg2.connect(
            host=config.DB_HOST,
            port=config.DB_PORT,
            database=config.DB_NAME,
            user=config.DB_USER,
            password=config.DB_PASSWORD,
            connect_timeout=10,
        )
        conn.autocommit = False
        cursor = conn.cursor()

        cursor.execute("""
            ALTER TABLE properties
                DROP CONSTRAINT IF EXISTS properties_property_status_chk;
            ALTER TABLE properties
                ADD CONSTRAINT properties_property_status_chk
                CHECK (property_status IN (
                    'For Sale','New Listing','Reserved','Under Offer',
                    'Sold','Exclusive','Delisted','Unknown','Off Market','Withdrawn'
                ));
        """)

        conn.commit()
        cursor.close()
        conn.close()
        logging.info("Migration 014 completed successfully.")
        return True
    except Exception as e:
        logging.error(f"Migration 014 failed: {e}")
        if 'conn' in locals() and conn:
            conn.rollback()
            conn.close()
        return False


if __name__ == '__main__':
    sys.exit(0 if run_migration() else 1)
