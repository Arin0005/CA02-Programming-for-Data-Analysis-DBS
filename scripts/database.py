import os
import oracledb
from dotenv import load_dotenv

load_dotenv()

def get_connection():

    connection = oracledb.connect(
        user=os.environ["ORACLE_USER"],
        password=os.environ["ORACLE_PASSWORD"],
        dsn=os.environ["ORACLE_DSN"],
        config_dir=os.environ["ORACLE_WALLET_PATH"],
        wallet_location=os.environ["ORACLE_WALLET_PATH"],
        wallet_password=os.environ["ORACLE_WALLET_PASSWORD"]
    )

    return connection