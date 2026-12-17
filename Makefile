CC ?= gcc
CFLAGS ?= -Wall -Wextra -O0 -g -fno-omit-frame-pointer -pthread
LDFLAGS ?= -pthread

TARGET := diy_room_demo
SRC := diy_room_demo.c

.PHONY: all run test clean

all: $(TARGET)

$(TARGET): $(SRC)
	$(CC) $(CFLAGS) -o $@ $< $(LDFLAGS)

run: $(TARGET)
	./$(TARGET) --tag DIYRoom

test: $(TARGET)
	python3 -m unittest discover -s . -p "test_*.py" -v

clean:
	rm -f $(TARGET)
