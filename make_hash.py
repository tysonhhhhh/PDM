from werkzeug.security import generate_password_hash

password = "MyStrongPassword123!"
password_hash = generate_password_hash(password)

print(password_hash)

# MyStrongPassword123!