# How V17webDAQ works — explained for kids

Hi! This page explains what this program does, how its parts work together, and how people use it. You do not
need to know any programming. If a word is new, look in [Words to know](#words-to-know) at the end.

## What is it for?

Scientists build **detectors**: machines that notice tiny particles flying through them. When a particle hits a
detector, the detector makes a very short electric **blip** — much shorter than a blink. It lasts a few billionths
of a second.

To see the blip, scientists use special electronic boards called **digitizers**. A digitizer is like a camera for
electricity: it measures the voltage (how strong the electricity is) again and again, super fast, and writes down
every number. Our boards, the **V1725**, take **250 million measurements every second** (the **V1730** even 500
million). Each measurement is called a **sample**, and a row of samples drawn as a line is a **waveform** — the
picture of the blip.

**V17webDAQ** is the program that tells the boards what to do, collects all those numbers, saves them, and shows
them on a web page, so the whole lab can watch at the same time. ("DAQ" means **D**ata **AQ**uisition: collecting
data.)

## Meet the team: the boards

Our lab has three V1725 boards, side by side in a box called a **crate**. Each has 16 inputs, called
**channels**; one detector cable goes into one channel. The first board is the **captain** (the "master"), the
others are the **helpers**.

The computer does not talk to the boards directly. In the crate there is one more card, the **V1718**: a
**messenger** that carries the computer's words (through a USB cable) to every board and brings their numbers
back. Only one program at a time may use the messenger.

The boards can be connected one after the other with cables, like children passing a message along a line:

```mermaid
flowchart LR
    C["Captain<br/>V1725"] -- "clock cable: the drum beat" --> H1["Helper 1<br/>V1725"]
    H1 -- "clock cable" --> H2["Helper 2<br/>V1725"]
    C -- "trigger cable: NOW!" --> H1
    H1 -- "trigger cable" --> H2
```

- The **clock cable** is like a drum beat that everybody marches to. Without it, every board has its own little
  heartbeat, and the heartbeats drift apart a tiny bit (a few millionths). With it, all boards hear the same beat,
  so later we can tell exactly which blips happened at the same moment.
- The **trigger cable** is like the captain shouting "**NOW!**". The captain watches its own channels. When a blip is
  big enough, it shouts, and every helper takes a picture at that very moment. One picture of all channels is
  called an **event**. (Instead of the captain, a machine called a pulser can shout, or the computer itself.)

How big must a blip be? That is the **threshold** — like a rule "only shout when the wave is taller than this line".

## The boards' own language: WaveDump

The company that makes the boards, CAEN, has its own small program for them, called **WaveDump**. People write
its settings into a text file, with words like `RECORD_LENGTH` (how long each picture is) or `TRIGGER_THRESHOLD`
(the threshold). V17webDAQ uses **exactly the same words**, so someone who knows WaveDump knows our settings
too. It can even read a WaveDump file, write one, and save the pictures the way WaveDump does.

One clever thing WaveDump does is finding the **baseline** (the flat line when nothing happens). It is like tuning
a guitar: listen to the note, turn the peg a little, listen again, until the note is just right. The program
takes a few pictures, looks where the flat line is, turns a knob (the **DC offset**), and repeats until the line
sits where we want it. Then it puts the threshold line a fixed distance above it.

## Meet the programs

V17webDAQ is not one program but a small team of programs. Think of a restaurant:

```mermaid
flowchart LR
    You(["You, with a<br/>web browser"]) --> Page["The web page<br/>(the menu and the screen)"]
    Page --> Server["The server<br/>(the manager)"]
    Server --> DAQ["The DAQ program<br/>(the cook)"]
    DAQ --> Boards["The boards<br/>(the oven)"]
    DAQ --> Files[("The data files<br/>(the photo album)")]
    Server --> Files
```

| Part | In the restaurant | What it really does |
|---|---|---|
| **The web page** | the menu and the screen in the dining room | what you see in your browser: buttons, settings, the waveforms |
| **The server** | the manager | knows who is allowed to do what, keeps notes, starts the cook, tells everybody what is happening |
| **The DAQ program** | the cook | the only one who talks to the boards (through the messenger): it sets them up, starts them, reads their numbers and writes them into files |
| **The simulator** | a pretend kitchen for practice | fake boards inside the computer, so we can test everything without the real ones |
| **The data files** | the photo album | every number the boards sent, kept exactly as they sent it (`.raw` files), and copies in the formats scientists like (`.root` files, and WaveDump's own files) |

Why is the cook a separate program from the manager? So that if the manager has to restart (for example after an
update), the cook keeps cooking — the measurement goes on.

## A map of the folders

When you open the project on GitHub, you see folders. Here is what lives in each one:

| Folder or file | What lives there |
|---|---|
| `src/v17webdaq/core/` | the **rule book**: what a correct setup looks like, the exact instructions each board gets, WaveDump's files, and how the photo album (the data files) is organized |
| `src/v17webdaq/daq/` | the **cook** (the DAQ program), the helper that talks to the real boards, and the **simulator** (the pretend boards) |
| `src/v17webdaq/web/` | the **manager** (the server): accounts, runs, files, the board check |
| `src/v17webdaq/web/static/` | the **web page** itself: pictures, colors, buttons, and the words in English, Chinese and Japanese |
| `tests/` | the **robot checker**: little programs that try every part and shout if something is wrong |
| `setup.sh`, `build.sh` | the **toolbox**: get the parts, put the program on the lab computer |
| `run_tests.sh` | starts the robot checker |
| `version.sh`, `CHANGELOG.md` | the **numbering**: every change gets a new version number (like v0.0.1) and a sentence about what changed |
| `README.md`, `INSTALL.md` | the instruction leaflets for grown-ups |
| `docs/` | this page |

## A run, step by step

Collecting data for a while is called a **run**. It is a bit like taking class photos:

1. **Plan the photo** (Configuration page): which boards, which channels, how tall the threshold line is, how
   long to measure, how the boards are cabled, where to save the files.
2. **Check that everybody is there** (Check boards): the program says "hello" to every board and asks "who are
   you?". Each board answers with its name, serial number and whether its clock works. Green means OK.
3. **Tell everybody the plan** (Send to boards, optional): each board gets all its settings and tunes its
   baselines, to see that it understands them.
4. **Start!** (Start run): the cook sets up every board again and gets them ready, the last helper first and the
   captain last, so nobody misses the captain's first shout. Sometimes the captain sends one special "go!" along the
   trigger cable, so every helper starts at the same moment.
5. **Watch** (the Run page): waveforms appear live, and numbers show how many events each board has recorded.
6. **Stop** (Stop, or when the time is up): the captain stops first, then every board, and the cook reads each
   board until its memory is empty.
7. **The album**: every board's numbers are saved in a `.raw` file; then each one is copied into a `.root` file,
   one extra file puts all boards' pictures of the same moment side by side (`RUN_built.root`), and each board's
   pictures are also written the way WaveDump writes them.

How do we know which pictures belong together? Each board **numbers** its pictures (0, 1, 2, …) and writes the
**time** on each one. With one "NOW!" for everybody, picture 5 of the captain is picture 5 of every helper — and
the times check that nobody missed one.

## How to use it (with a grown-up from the lab)

1. The program runs on the lab's computer. You reach it through a **secret tunnel** made with a command called
   `ssh`: `ssh -L 8780:localhost:8780 DAQ-COMPUTER`. Keep that window open.
2. Open the address **http://localhost:8780** in your browser.
3. Without signing in you can **watch** (you are a "viewer"). To press the buttons that change things, a grown-up
   signs in as an **operator**. The **admin** manages who may sign in.
4. Want to practice without the real boards? In **Settings** switch on the **simulator**. Then everything works with
   pretend boards, and the page reminds you that the data are pretend.

## Words to know

| Word | Meaning |
|---|---|
| **sample** | one measurement of the voltage: one number |
| **waveform** | many samples in a row, drawn as a line: the picture of a blip |
| **channel** | one input of a board, for one detector cable |
| **trigger** | the signal that says "take a picture NOW" |
| **threshold** | how big a blip must be to start a trigger |
| **baseline** | the voltage when nothing happens: the flat part of the line |
| **DC offset** | the knob that moves the baseline up or down |
| **event** | one picture of all channels at one moment |
| **event counter** | the number a board writes on each picture: 0, 1, 2, … |
| **timestamp** | the time of an event, counted in steps of 8 billionths of a second since the board started |
| **crate** | the box the boards sit in, which gives them power |
| **V1718** | the messenger card between the computer and the boards |
| **WaveDump** | CAEN's own small program for these boards; V17webDAQ speaks its language |
| **run** | collecting data for a while, from Start to Stop |
| **simulator** | pretend boards inside the computer, for practice and tests |
| **bug** | a mistake in a program |
| **test** | a little program that checks that another program does the right thing |

## How we hunt for bugs

Programs are written by people (and helpers like an AI assistant), and people make mistakes. So we check a lot:

- **The robot checker** (`./run_tests.sh`) runs its little tests every time something changes: it makes pretend
  runs with the simulator and checks every number in the files.
- **A robot that looks at the page**: a browser without a screen opens every page, in light and dark, and takes
  pictures, and we look at them.
- **Fresh eyes**: other helpers write the tests without having written the code, because the writer of a mistake
  often does not see it.

Here are four bugs found while building V17webDAQ, explained with everyday pictures:

- **Waiting for a smile that never comes.** A test said: "take 15 photos, then stop". But nobody ever said
  "cheese" (nothing triggered the board), and there was no time limit. So the pretend camera waited… for 19 hours!
  The fix: every test now has a time limit, and the cook first checks the plan and refuses one that cannot work.
- **Zero means "no"?** The page got a list of the channels that are on: "0, 2, 5". But one part read it as a list
  of yes/no answers, one per channel. To a computer the number 0 can mean "no", so channel 0 looked switched off,
  and channel 1 looked on because the second number, 2, is not zero! The fix: turn the list of numbers into a real
  yes/no list first.
- **The mirror.** You can move a threshold line during a run. When it was saved for the next run, the program kept
  only "how far from the baseline", not "above or below". A line put on the wrong side came back on the right side,
  like in a mirror. The fix: a line on the wrong side is not kept, and the page says why.
- **The file that lies about its size.** Linux has pretend files that say "I am empty" but go on forever. One part
  checked the size first ("empty, fine!") and then read the whole file, which could have filled the computer's
  memory. The fix: never read more than a WaveDump file can be (1 MB), whatever the file says about itself.

Every bug we fix gets its own little test, so the robot checker would notice if the same mistake ever came back.
