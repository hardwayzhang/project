CC ?= gcc
CFLAGS ?= -g -O0 -fno-omit-frame-pointer -Wall -Wextra

TARGET := demo/cow_demo

.PHONY: all clean run

all: $(TARGET)

$(TARGET): demo/cow_demo.c
	$(CC) $(CFLAGS) -o $@ $<

run: $(TARGET)
	./$(TARGET)

clean:
	rm -f $(TARGET)
