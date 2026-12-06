package main

import (
	"bufio"
	"fmt"
	"math/rand/v2"
	"os"
	"strconv"
	"strings"
)

func main() {
	secret := rand.IntN(100) + 1
	attempts := 0

	scanner := bufio.NewScanner(os.Stdin)
	for {
		fmt.Print("Guess (1-100): ")
		if !scanner.Scan() {
			break
		}

		guess, err := strconv.Atoi(strings.TrimSpace(scanner.Text()))
		if err != nil {
			fmt.Println("Not a number")
			continue
		}

		attempts++
		switch {
		case guess < secret:
			fmt.Println("Too low")
		case guess > secret:
			fmt.Println("Too high")
		default:
			fmt.Printf("Correct! Attempts: %d\n", attempts)
			return
		}
	}
}
