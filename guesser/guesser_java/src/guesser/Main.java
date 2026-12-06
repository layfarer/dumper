package guesser;

import java.util.Random;
import java.util.Scanner;

public class Main {
  public static void main(String[] args) {
    int secret = new Random().nextInt(1, 101);
    int attempts = 0;

    try (Scanner in = new Scanner(System.in)) {
      while (true) {
        System.out.print("Guess (1-100): ");
        if (!in.hasNextLine()) break;

        int guess;
        try {
          guess = Integer.parseInt(in.nextLine().trim());
        } catch (NumberFormatException e) {
          System.out.println("Not a number");
          continue;
        }

        attempts++;
        if (guess < secret) {
          System.out.println("Too low");
        } else if (guess > secret) {
          System.out.println("Too high");
        } else {
          System.out.println("Correct! Attempts: " + attempts);
          break;
        }
      }
    }
  }
}
