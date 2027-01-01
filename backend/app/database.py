"""
Database Connection Management
Handles MongoDB connection with Motor async driver.
"""
from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase
from typing import Optional
import logging

from .config import get_settings

logger = logging.getLogger(__name__)

# Global database client
_client: Optional[AsyncIOMotorClient] = None
_database: Optional[AsyncIOMotorDatabase] = None


async def connect_to_database() -> None:
    """Initialize database connection."""
    global _client, _database
    
    settings = get_settings()
    
    try:
        _client = AsyncIOMotorClient(
            settings.MONGO_URL,
            serverSelectionTimeoutMS=10000,
            connectTimeoutMS=10000,
            socketTimeoutMS=20000,
            maxPoolSize=10,
            minPoolSize=1,
            retryWrites=True,
            retryReads=True,
        )
        _database = _client[settings.DB_NAME]
        
        # Verify connection
        await _client.admin.command('ping')
        logger.info(f"Connected to MongoDB database: {settings.DB_NAME}")
        
        # Create indexes for performance
        await create_indexes()
        
    except Exception as e:
        logger.error(f"Failed to connect to MongoDB: {e}")
        raise


async def close_database_connection() -> None:
    """Close database connection."""
    global _client
    
    if _client:
        _client.close()
        logger.info("Closed MongoDB connection")


async def create_indexes() -> None:
    """Create database indexes for performance optimization."""
    global _database
    
    if _database is None:
        return
    
    # Users collection indexes
    await _database.users.create_index("email", unique=True)
    await _database.users.create_index("role")
    await _database.users.create_index("franchise_id")
    
    # Customers collection indexes
    await _database.customers.create_index("email")
    await _database.customers.create_index("phone")
    await _database.customers.create_index("franchise_id")
    await _database.customers.create_index([("first_name", 1), ("last_name", 1)])
    
    # Appointments collection indexes
    await _database.appointments.create_index("customer_id")
    await _database.appointments.create_index("technician_id")
    await _database.appointments.create_index("scheduled_start")
    await _database.appointments.create_index("status")
    await _database.appointments.create_index("franchise_id")
    
    # Estimates collection indexes
    await _database.estimates.create_index("customer_id")
    await _database.estimates.create_index("status")
    await _database.estimates.create_index("created_at")
    
    # Invoices collection indexes
    await _database.invoices.create_index("customer_id")
    await _database.invoices.create_index("status")
    await _database.invoices.create_index("invoice_number", unique=True)
    await _database.invoices.create_index("due_date")
    
    # Payments collection indexes
    await _database.payments.create_index("invoice_id")
    await _database.payments.create_index("stripe_payment_id")
    await _database.payments.create_index("created_at")
    
    # Documents collection indexes
    await _database.documents.create_index("user_id")
    await _database.documents.create_index("document_type")
    await _database.documents.create_index("expiration_date")
    
    # Leads collection indexes
    await _database.leads.create_index("status")
    await _database.leads.create_index("source")
    await _database.leads.create_index("created_at")
    await _database.leads.create_index("email")

    # Review requests collection indexes
    await _database.review_requests.create_index("token", unique=True)
    await _database.review_requests.create_index("appointment_id")
    await _database.review_requests.create_index("status")
    await _database.review_requests.create_index("created_at")

    # Prospects collection indexes
    await _database.prospects.create_index("business_category")
    await _database.prospects.create_index("outreach_status")
    await _database.prospects.create_index("place_id", unique=True, sparse=True)
    await _database.prospects.create_index("created_at")
    await _database.prospects.create_index("import_id", sparse=True)

    # Bulk lead imports (one record per Google Maps scrape)
    await _database.lead_imports.create_index("id", unique=True)
    await _database.lead_imports.create_index("created_at")
    # Set only while an import runs, so one search cannot be started twice at once.
    await _database.lead_imports.create_index("active_key", unique=True, sparse=True)
    
    # Outreach collection indexes
    await _database.outreach.create_index("prospect_id")
    await _database.outreach.create_index("sent_at")
    await _database.outreach.create_index("provider_id", sparse=True)

    # Prospect lookups used by the public booking page and the drip runner
    await _database.prospects.create_index("public_token", unique=True, sparse=True)
    await _database.prospects.create_index([("sequence_status", 1), ("next_touch_at", 1)])

    # Used by the daily run to pick the next businesses, and to avoid writing
    # to one address twice when it is listed for several locations
    await _database.prospects.create_index(
        [("business_category", 1), ("outreach_status", 1), ("fit_score", -1)])
    await _database.prospects.create_index("contact_email", sparse=True)
    await _database.prospects.create_index("outreach_start_day", sparse=True)
    await _database.prospects.create_index("email_domain", sparse=True)
    await _database.prospects.create_index("outreach_email", sparse=True)
    await _database.outreach.create_index("to_email")
    await _database.outreach.create_index("public_token", sparse=True)
    await _database.prospects.create_index("call_candidate", sparse=True)

    # Addresses that must never be emailed again (unsubscribes, bounces, complaints)
    await _database.outreach_suppressions.create_index("email", unique=True)
    
    logger.info("Database indexes created successfully")


def get_database() -> AsyncIOMotorDatabase:
    """Get database instance."""
    global _database
    
    if _database is None:
        raise RuntimeError("Database not initialized. Call connect_to_database() first.")
    
    return _database


# Collection accessors for convenience
def get_users_collection():
    return get_database().users


def get_customers_collection():
    return get_database().customers


def get_appointments_collection():
    return get_database().appointments


def get_estimates_collection():
    return get_database().estimates


def get_invoices_collection():
    return get_database().invoices


def get_payments_collection():
    return get_database().payments


def get_documents_collection():
    return get_database().documents


def get_franchises_collection():
    return get_database().franchises


def get_audit_logs_collection():
    return get_database().audit_logs


def get_leads_collection():
    return get_database().leads


def get_prospects_collection():
    return get_database().prospects


def get_outreach_collection():
    return get_database().outreach


def get_suppressions_collection():
    return get_database().outreach_suppressions


def get_outreach_state_collection():
    return get_database().outreach_state


def get_outreach_removals_collection():
    """Contacts that still have to be taken out of Instantly."""
    return get_database().outreach_removals


def get_settings_collection():
    return get_database().settings

def get_review_requests_collection():
    return get_database().review_requests

