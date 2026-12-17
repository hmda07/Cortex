import sys
from app import application
from cortex.business_watches import process_watches
if __name__=='__main__':
    with application.app_context():process_watches(int(sys.argv[1]))
