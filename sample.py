import logging

import fastcat

# fastcat logs what it does; DEBUG shows everything
logging.basicConfig(level=logging.DEBUG)

f = fastcat.FastCat(language='pt')

print(f.get_current_language())

# Initializes the redis database with Wiki data
print(f.load())

# Sample usage
f.broader("Portugal")

print('Done')
