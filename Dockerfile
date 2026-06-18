# Використовуємо офіційний образ Playwright з підтримкою Python
FROM mcr.microsoft.com/playwright/python:v1.44.0-jammy

# Встановлюємо робочу директорію
WORKDIR /app

# Копіюємо requirements.txt та встановлюємо залежності
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Встановлюємо тільки необхідний браузер (Chromium)
RUN playwright install chromium

# Копіюємо решту файлів проекту
COPY . .

# Створюємо директорію для даних користувача (браузерних кешів)
RUN mkdir -p /app/user_data && chmod 777 /app/user_data

# Налаштовуємо змінні оточення
ENV PYTHONUNBUFFERED=1
ENV HEADLESS=True

# Відкриваємо порт
EXPOSE 5000

# Команда для запуску
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "5000"]
