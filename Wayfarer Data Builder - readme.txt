Wayfarer Data Builder 0.7.13
===========================

Makes the quest data for Wayfarer's Journal from your own load order: for each quest and stage, who to talk to
about what, what to kill, what to get and where to go, and where those people and things are in the world. It reads
the game's files directly; the game doesn't need to be running.

How to use it
1. In Mod Organizer, make an empty mod (for example "Wayfarer Quest Data") and put "Wayfarer Data Builder.exe" in it.
2. Run the .exe from that folder (double-click it). It reads your OpenMW profile
   (Documents/My Games/OpenMW/openmw.cfg: your data folders and content list) and writes a "questData" folder
   next to itself. It takes about half a minute.
3. Enable that mod in Mod Organizer, and turn off any older "Quest Data" folders (Quest Guider Lite's), so only
   one questData is in the load order.
4. Start the game. Wayfarer's Journal converts the new data the first time (a message says so).

Run it again after adding or removing mods that have quests.

From 0.5 it also writes travel.yaml: the travel services (boats, silt striders, airships, guild guides), where each
stands and where it goes. Wayfarer's Journal 0.7 or newer uses it to point the way to places no door leads to, such
as Tel Eurus (reached by airship). Run it again once to get it.

From 0.5.14, an answer that checks a variable (a global, or one of the speaker's own) is followed to the script
that sets it, when one object's script does: on a container, while an item is in it, the step is to put the item
there ("Put the fake soul gem in Galbedir's desk", then speak to Ajira; the forged deed into the chest in Erroneous
Documents; Chimarvamidium back into Sirilonwe's chest); otherwise that script's own conditions, or having the item
it is on, or going to the object. And a death that can come at any time (Pemenie killed) no longer hides the step
that really comes next: having agreed to take Pemenie to Gnaar Mok, that is the step, and before answering her,
speaking with her about making a deal.

From 0.5.22, quests that count kills: a global the scripts of people or creatures add one to as each dies (or is
used), and that a step checks. Magical Missions Recharged's fleas each add one to FleaKills, and Edwinna Elbert only
thanks you at six, so the step is now to kill them, with a marker on each, before speaking to her. Likewise the Skaal
village's werewolves, the Frostmoth smugglers, Barenziah's assassins, the Telvanni councillors for Telvanni Hortator,
and some fifty quests of Tamriel Rebuilt (Falengar's gang, the Vys-Assanud cultists, Kiseen's smugglers...), Skyrim:
Home of the Nords, Project Cyrodiil, Death and Taxes and others. Needs Wayfarer's Journal 0.7.38 to show them.

From 0.6.0, conversation checks: a wj_talks folder (64 small Lua files) beside the quest data, which Wayfarer's
Journal 0.8.0 reads as it needs them. For every line that moves a quest on, it keeps who says it, its conditions, the
lines before it in the order the game searches its topic that could be said instead (the game says the first whose
conditions hold), and the questions it answers. In game the journal checks them against your quest stages, items,
the dead and your factions, so it doesn't send you to someone who would say something else: Hlaren Ramoran after he
has agreed, Marlene before you have proof, Ignatius Jureilius, who only sends you to Yngskar Pale-Trick. Dialogue
order follows OpenMW's (a line goes after the one its previous-link names). The builder takes longer, about a minute
for a large load order.

From 0.6.1, places only a key gets you into: a room or building whose every way in is a door locked at 100 that needs
a key, where no script or answer unlocks it. A quest's person or thing there is marked with the keys, and the keys go
in the quest data too: where one lies, or the chest or creature that has it. Only keys you can find, or that someone
gives you in conversation, count; one only someone carries (Ovis Velas's key to Velas Manor) or a script hands you is
left out, and those quests show as before. A script that moves you somewhere counts as a way in only from where its
object is (Fate of Morrowind's door into Vivec's palace stands in The Beginning of the End, not in Vivec).

From 0.6.2, a global an answer needs that no one object's script sets is kept in the quest data (it used to be left
out, which made that answer look open to anyone): Rise of House Telvanni's RoHT_PCKilledDukeDren, before which
Velanda Omani's answer for Duke Dren's killer isn't the way on. Wayfarer's Journal 0.8.7 reads such globals as the
game has them. The answers' player-level conditions are kept for the conversation checks
as well. Wayfarer's Journal 0.8.6 uses both: Vivec is no longer the step in Hortator and Nerevarine before Tholer
Saryoni gives you the key to his palace.

From 0.6.4, a stage a script's count sets partway through a quest (kills it counts) is no longer taken as where the
quest begins, when it has stages before it: those come first. Morrowind Extended Cut's "Camonna Tong: Associates of
Traitors" began at killing Attelivupis and his four guards, so Hlaalu Hortator showed "Kill Durus Amphia, Crito
Spurius and 3 others" as another way past Nevena Ules, for players who never started the Camonna Tong line (or had
killed Orvas Dren, who gives it). Also Bloodbath, Criminal Trade, The Maw of Oblivion, Invasion from Above, Assault
on Lake Coronati, Storm Over Stormgate and Roadside Picnic now begin at their first stage. Any Wayfarer's Journal.

From 0.6.5, the quest data also says at which stages a topic a step asks about can't have been heard yet: you can only
ask about a topic you know, and you learn one when a line you're shown names it or AddTopic adds it. Wayfarer's
Journal 0.9.8 hides those steps until then (Andreas Tucca and the artifact of chaos, which only the Artist names; Brevel
and the hell of a mess, which his greeting at the end says), unless the topic is in your journal already. Unsure
counts as heard. Older Wayfarer's Journal versions ignore it.

From 0.7.11, an answer that writes a stage and starts a script, which then writes a later stage of the same quest
that only it writes, leads to that stage. Vedam Dren's "Let's begin" writes The Grand Council's 15 and starts the
script that writes 20 once each Great House has settled, so the only step the journal had there was asking Galdal
Omayn to begin the assault (The Bitter End's step, giving up on the Council). It now heads for 20, whose steps are
each House's "present their demands" (granting two of a House's demands wins it), all of them needed, each until that
House has pledged or withdrawn. Most of the other stages this links are waits ("It has been a day..."), and Book Club
now sends you to the meeting. Older journals read it as well.

From 0.7.13, a stage written by a script that no object carries, which the scripts of placed objects start, is
reached where those objects are, under the conditions they start it on; and when they wait on a global one object's
script sets, at that object. The Citadels of the Sixth House's 20 is written by EndGame, which the detectors in
Akulakhan's Chamber start once HeartDestroyed is set, which the Heart of Lorkhan sets when struck. Nothing led there, so
after Dagoth Ur's final questions the journal went straight to Azura, who only appears afterwards, and sent you to the
empty spot where she will stand. It now sends you to the Heart of Lorkhan. Only a script that writes its one stage as
soon as it runs counts (not a timer, a watch for a death, or a mod's skip of the main quest), and not one an item
starts. Older journals read it as well.

From 0.7.12, an answer to a numbered choice is only taken as asked by a line of another mod, said by anyone, when
nothing closer asks it: the speaker's own lines and its own mod's come first, then the files its mod builds on. The
game matches answers to choices by number, and many mods' greetings for anyone offer a Choice 1, so a line of Tel
Uvirith's for once Irarak is dead counted as asking Arvesa's dying words after Dagoth Ur, and the journal showed
speaking with her in his citadel before Dagoth Ur was dead. It now shows what comes first (asking Dagoth Ur about
final questions). Some 30 quests lose a step that only such a line led to. Older journals read it as well.

From 0.7.10, a stage nothing writes (no answer or script has it, and the data knows no way to it) is no longer taken
as the next stage; what follows it is. Arvesa's Trade Requests has an unused entry at 6 between Riratah's job (5) and
having the four lists (10), so the journal had no step there. And a stage a script writes once some globals are set,
each set by someone's answer ("Set OR_TR1 to 1" as Tytus Drateri hands over his list), now has those answers as its
steps, each until its global is set, all of them needed ("all"; Wayfarer's Journal 0.9.22 joins them with "and"). A
global's starting value isn't such a step: Book Club writes 35 when the meeting is missed, its state still 0.

From 0.7.9, the output also has wj_doors: the doors into interiors in each outside cell, where they stand and where
they lead. Wayfarer's Journal 0.9.22 reads its map's and compass's doors from it, so the game no longer reads in each
outside cell the map shows (10 to 54 ms a cell). And a stage the data gives nothing after, where a script then hands
you an item a lower stage of the same quest wants, now leads to that stage ("then"): The Citadels of the Sixth House's
false Sunder (20) is followed by the real one (15) from the ash statue in Vemynal, Hall of Torque, where the journal
showed no step and, with "last entry means done", called the quest finished. Older journals ignore both.

From 0.7.8, an item that something's own script hands you, and that nothing else places or carries, is looked for
where that thing is. With Cutting Room Floor's Dagoth Unholy Trinity, Dagoth Vemyn carries a false Sunder and the ash
statue of Sunder in the Hall of Torque gives the real one, so after Keening the journal now sends you to Vemynal.
(Not for keys, and not for what someone already carries: the Museum of Artifacts' cases give back what you donated.)

From 0.7.7, everywhere a script or an answer moves someone to is kept (one entry per place), not only the first
three. A companion is moved to dozens of places: Arvesa to 42, and the first three missed her quarters in Sehren, so
the journal sent you to where she started out. Wayfarer's Journal 0.9.21 looks in all of them.

From 0.7.6, a part of a counted goal that only a death counts for (Archmagister Gothren's seat) is tied to the quest
of the goal's name where you speak with that person, so that quest's entries keep the goal's list in the journal.

From 0.7.5, the talk checks (wj_talks) keep each quest's data as one packed string, which Wayfarer's Journal 0.9.18
unpacks only for the quests it looks at. As tables, the talk data of the quests in a journal took some 50 MB of the
journal's memory. Older journals can't read it: use 0.9.18 or newer with it.

From 0.7.4, an ending a death leads to, whose entry reads as the quest gone wrong (someone angry or let down, no
reward, you expelled or refused further work), is marked failed: "Calaniel was deeply upset that I killed a citizen
of Dagon Fel". It goes by the entry's wording, in English: a death the quest wants ("thanked me for killing the
traitor") isn't one, nor an ending with both ("displeased, but grateful"). Wayfarer's Journal 0.9.17 doesn't offer
steps that lead there, and marks a quest that ended there as failed.

From 0.7.3, two stages one conversation writes, one for a woman and one for a man, are two ways to the same point:
what leads to one leads to both, neither follows the other, and what follows one follows both. Nileno Dorvayn's
orders (House Hlaalu: Disguise) and Anarelle's amulet were linked one after the other, so the journal had no step on
for one sex.

From 0.7.2, a way to a stage also says the disposition the one to talk to must have towards you (Master Neloth gives
his vote for Hortator at 70; a question's own counts when it needs more than the answer: Mistress Dratha lets a man
plead at 80), the player's sex it is for, and the rank in a faction it needs. And a global that counts how much of a
goal is done, item by item, is written out with its items: a script that sets it to 0 and adds one for each (Tamriel
Rebuilt's count of the Telvanni votes: each councilor who voted for you, or is dead; Archmagister Gothren only dead),
or answers that add one as they write a quest's stage (the tribes that have named you Nerevarine, any four of six).
Wayfarer's Journal 0.9.14 shows those as the goal's parts, with how many are done; older versions ignore them.

From 0.7.1, an answer given only in the conversation that writes another quest's stage, from a question that can't be
asked again once it has, needs that quest still below that stage: Tamriel Rebuilt's "Continue" after Aryon's vote is
the only way to his word on the mainland councilors, so once he has voted, "Ask Aryon about Telvanni Hortator" is no
longer shown beside the councilors still to ask (he only says he has given his vote).

From 0.7.0, a stage isn't followed by one the conversation can no longer reach: once the journal is there, the
speaker says something else instead (Bedraflod's "I gave already" after his 5 gold; Aryon's "I have given you my own
vote", so Telvanni Hortator ends at his vote instead of showing no step), or the line needs an earlier stage.
Near-identical entries written the same way (Aryon's three wordings of his vote) don't follow one another either.
Odirniran now goes to Milyn Faram, then Remasa Othril, without the refuse and kill-your-ally routes; Crassius Curio's
vote ends his part; and a way to a step that also needs someone dead is dropped beside the same way without the
death.

From 0.6.8, once a part of a quest made of parts has given what its ending needs (Yngling Half-Troll's vote for
Hlaalu Hortator, bought), killing that person is no longer shown as the step after: the part waits on the ending
(Crassius Curio) like the other councilors'. From 0.6.9 that stage is also marked as where the part ends, as
the journal otherwise took the next stage up (his death) as the way on.

From 0.6.7, an answer that waits on a variable only scripts change, in a way the data can't describe, isn't shown
beside a way that can be: Pax Redoran's Yngling Half-Troll names you Hortator once the three blighted rats in his
basement are dead, and "Hlaalu Hortator" now says to kill them first instead of to ask him straight away (his answer
for curing them reads a counter he doesn't have). The vanilla Exterminator quest says the same.

From 0.6.6, a line only teaches a topic when it comes from a mod that has the topic (or one made against it), or
names it as a name: plain Morrowind's Hlaren Ramoran saying "I have one more request" no longer counts as giving you
Greymarch Dawn's "one more request", while its Ashmelech still gives you Pax Redoran's. And an ending a script
watches for you to use or reach (Brushstrokes of Chaos's Wabbajack fragment, a stronghold's build timer) is shown
only once the steps before it are done, not from the moment the quest begins.

From 0.6.3, an answer that only comes up in a conversation follows the stages its question is asked at: Staunch-Roots
asks "Do you have any books for me?" once Slave Rising is at 10, and the answer that sets 25 names no stage itself, so
before, freeing him was taken as the step after 10. An answer someone only offers while you carry something (Brogna
gra-Uzuk's "[Give her the jerky.]", inside an "if" on the player's items in her script) now needs that item. A topic
only a script gives you as it moves a quest on ("attacked while sleeping", which the Sleepers' script gives you with
Sleepers Awake 3) is asked about only once that quest has got there. Questions several answers deep (Chalda's
Caldera Priory, six before her offer) are followed all the way in the conversation checks, not cut off at four.
Wayfarer's Journal 0.8.9 uses all of these.

From 0.5.31, an answer only a faction's members get, from the same person on the same topic, isn't the next step
after the answer everyone else got: Hlaren Ramoran, Miner Arobar, Garisa Llethri and Brara Morvayn agreeing to name
you Hortator (50) is where their parts of Redoran Hortator end, not a step before their answer for Redorans (60). The
journal showed "Ask Hlaren Ramoran about Redoran Hortator" after he had agreed. Likewise Master Vaerin turning you
down as a Temple pawn is his Temple version of turning you down, so the step after it is winning his vote.
(Wayfarer's Journal 0.7.52 needed for the journal to stop there.)

From 0.5.30, an outcome nothing follows: when the other result of the same step can't happen any more and nothing
else can follow, the stage is marked as where that quest ends ("end"), though the game doesn't mark it finished.
Project Cyrodiil's alms collections (each priest gives or refuses, once), The Paralyzed Barbarian, Bounty: Jarus
Trasius and others are now complete at either outcome. (Wayfarer's Journal 0.7.51 reads it.)

From 0.5.29, a Journal command to an index with no journal entry counts as a stage too (OpenMW sets the index all
the same), when a later step waits on it: Death and Taxes' Blocked at Septim's Gate (31) and You Bear the Mark
(37), The Natural, Estate Sale, The Warlords and others now show the step between.

From 0.5.28, two gaps found by playing every stage of every quest:
- A stage the next step can't follow from: when nothing says what comes next, the one picked is no longer one whose
  every way wants the quest elsewhere than where it is. Castle Karstaag at 10 waited on 20, which Korst Wind-Eye
  only sets for those already at 20; the way on is 30, "Castle Karstaag", once the bear hunt is done.
- Stages set without a journal entry (SetJournalIndex) that a later step waits on are kept, with what sets them, so
  the step before shows (Finding Their Way's 62: be near Alvu Sareleth, then he speaks to you).

From 0.5.27, an answer given only to a faction's members: asked for his vote as Hortator, Hlaren Ramoran names a
Redoran outright, but tells an outsider he doesn't trust them; then the step is to win Athyn Sarethi's word, which
he follows. The journal showed asking him again (the members' answer). The same for Miner Arobar, Brara Morvayn and
Garisa Llethri. (Responses said only to a faction's members are now marked as such.)

From 0.5.26, two things about following someone:
- An escort is one step: "Bring Sinnammu Mirpal to Ald Daedroth, Inner Shrine", not "go to Sinnammu Mirpal" or "go
  to the Inner Shrine", either one. Their follow script sets the stage once they arrive, or once you are in the place
  with them; both ways are now the one step. Also Huleeya, Itermerel, Tarvyn Faren, Saprius Entius, Falura Llervu
  and Hides-His-Foot.
- An answer that ends its question for good: Morrowind Extended Cut's Hlireni Indavel, once you've danced for her
  (or threatened her, or given Sheogorath's word), only says "Your friends will be safe here", so her other answers
  are no longer listed as what comes next; taking Sinnammu to the Inner Shrine is.

From 0.5.25, a conversation that is a way round isn't the only way on: after Sinnammu Mirpal agrees to come to Ald
Daedroth, talking Hlireni Indavel round ("Player of the Game") is one way to make it safe, but taking Sinnammu to
the Inner Shrine is what the quest waits on, and it was never shown. When every next step is an answer in
conversations and all of them lead on to one stage a script sets, that stage can follow straight away too.

From 0.5.24, three ways a step went missing:
- A question asked again: having told Caius Cosades you won't hand over the package (or won't join the Blades), he
  asks again, so giving it is still the next step. With Morrowind Extended Cut, whose script can end the main quest's
  steps at any time, Report to Caius Cosades showed nothing to do after a "no".
- An ending open all along isn't what a stage leads to: with a mod's other endings for Zainab Nerevarine (open from
  stage 22), giving Falura Llervu her presents skipped her coming to the yurt. Some forty stages of the original game
  and a hundred and fifty with Tamriel Rebuilt now show the step in between first (Mages Guild Monopoly, Catch a Spy,
  Ash Statue, A Contact in the Dark Brotherhood and others).
- Two outcomes of one script (The Bitter Cup's) aren't one after the other.

From 0.5.23, a note a script writes at a death ("I have slain one of the war-loving Erabenimsun") says whose deaths
can write it, so the journal can tell a killing the quest wants (Ranabi, one of the gulakhans Manirai wants dead) from
one that spoils it (one of the Zainab, while Kaushad wants Calvario dead). Needs Wayfarer's Journal 0.7.43.

From 0.5.21, someone a question needs dead before its answer is the step to take first: Ashkhan Kaushad asks "So
you killed the vampire Calvario?" before naming you Zainab Nerevarine, so the journal says to kill Calvario in Nerano
Ancestral Tomb, with the marker on him. Likewise the Warlords, Mysterious Killings in Vivec, Estate Sale, Slay Dagoth
Tanis and some seventy other stages with Tamriel Rebuilt.

From 0.5.20, when all that could follow a stage is something a script sees happen, the conversations before it
that wait on other quests' progress are the way on, and the journal shows those quests' steps meanwhile: in Sabotage
on Tel Eurus, the investigation (the leads, Draven's Floating Ruins) instead of "Kill Mister Grumbo". Also the steps
in between in Meet Mehra Milo, Sixth House Base, Bandits in Suran, The Vampire Hunter, Dwemer Books and others.

From 0.5.19, something a script sees happen at any point (Mister Grumbo killed, a scout dead) is no longer the
step to head for when a conversation that names the stage you're at follows it: report to Master Draven in Sabotage on
Tel Eurus, let Marlene know the thief is gone, tell Servas that Goves left town, thank-yous in Home to Roost, Temple:
Disembodied and others.

From 0.5.18, an ending a script watches for over a stretch of the quest (Nerile Andaren's death, at any point
of the Crimson Plague) no longer stands in for the next step: reporting back to Nerile Andaren is the step after
each delivery, and Hannat Zainsubani's escort, the Dwemer Staff and the Expedition to Barzamthuand get theirs too.
And the step chosen when only endings follow is never one that comes after another ending: Inanius Egg Mine asks
for the queen, not Avon Oran's bribe, and Sweet Vendetta's report after killing Vidam Deris is no longer the bribe's.

From 0.5.17, when all that could follow a stage is something that can happen at any point (a kill, a
script by a place), the conversation that names no stage and comes before them is the step to take: Sabotage on
Tel Eurus sends you up to Master Draven, not straight to Mister Grumbo, and many vanilla Miscellaneous quests (the
Paralyzed Barbarian, New-Shoes Bragor, the Man Who Spoke to Slaughterfish) get their talking steps back.

From 0.5.16, an answer only counts the questions that can really lead to it. Sul-Matuul asks "Continue"
with the same answer number when he first sends you to Kogoruhn and when you bring him the three tokens; the
answer that sets the Third Trial needs the quest further on, so only the second counts, and the tokens (corprus
weepings, the Dagoth goblet and the Shadow Shield) become the steps before it.

From 0.5.15, a step that wants you carrying something the quest itself gave you is the way on, not another route:
Caius Cosades' package with LDM - Context Matters, whose Bacola Closcius tells you where Caius lives only while you
carry it, and plain Morrowind's Corprus Cure (the Dwemer puzzle box for Divayth Fyr), New Clothes, Deliver Cure
Disease Potion and others. Likewise bringing something along when nothing else is offered: the strongholds' builders
with your contract, Dwemer Warbots' scrap metal, Warlords' trophies.

From 0.5.13, a check that another quest hasn't got past a stage yet counts as met, not as something to wait for:
Sul-Matuul's "Third trial" only checks that Dagoth Ur isn't dead yet, so after Nibani Maesa's seven trials
("The Path of the Incarnate") the journal says to speak with him, instead of pointing to Moon-and-Star in the
Cavern of the Incarnate. "Report to Caius Cosades" likewise says to report to Caius once you have the package.

From 0.5.12, an answer that checks how far a quest has got is held to its question's check too: Gilvas Barelo's
answer only checks that "Mehra Milo and the Lost Prophecies" has begun, but he only asks once Mehra has sent you, so
the journal no longer points to him straight after Caius's orders. Quests whose answers are alternatives (what you
told Baren Alen in "The Hlaalu Vault", how "Routine Delivery" went) no longer treat them as steps one after another.

From 0.5.11, people a script or a conversation moves somewhere else also get the places they are moved to
(Caius Cosades's orders put Mehra Milo in a cell of the Ministry of Truth). Wayfarer's Journal 0.7.24 or newer
looks for them there and points to where they really are.

From 0.5.10, that also works when the item is asked for a few lines before the answer that moves the quest on
(Liternabi takes her amulet, then three "Continue"s later breaks the curse): "Legend of the Boots of Blinding
Speed" now says to get the amulet from the kwama forager in Akimaes-Ilanipu Egg Mine first.

From 0.5.9, when someone only asks for an item once you are carrying it ("Will you hand it over?") and your
answer moves the quest on, the journal says to find that item first: "The Hair Shirt of St. Aralor" now says to get
the Hair Shirt (and where it is) before speaking with Uvoo Llaren, instead of only to speak with him.

From 0.5.8, a quest that only records things as they happen (Patch for Purists' "The Citadels of the Sixth House",
noting each Sixth House lieutenant you kill) gets no next step: having killed Dagoth Araynys, it no longer says to go
to Keening.

From 0.5.7, when a conversation gives a choice of answers and each takes the quest a different way, the journal
no longer points at the way you didn't take: having sent Raryn Ulvel away in Morrowind Extended Cut, it no longer
says to speak with him (he has gone) but to kill Dagoth Araynys. Answers given one after another in the same
conversation still follow each other as before.

From 0.5.6, a step taken by speaking to anyone who fits rather than someone by name (a guard in the Redoran Prison
Cells, a bookseller in Vivec, any member of a faction) is kept, with the place, class, faction and race the response
asks for; Wayfarer's Journal 0.7.17 or newer shows it as "Ask a Tribunal Temple guard about Jiub". Older versions of
the journal leave such steps out, as before.

From 0.5.5, when the only steps the quest data names after a stage are ways to end the quest (someone dead, the
job turned down), the journal also gets the step a script or a conversation takes the quest on by: taking Sendus
Sathis his food instead of "Kill Sendus Sathis", curing Assantus Hansar instead of killing him.

From 0.5.4 it also finds where people, creatures and things that a script or an answer makes appear (PlaceAtPC,
PlaceAtMe, PlaceItem, PlaceItemCell) turn up, when they're placed nowhere else: New Ilunibi's Vile Creature, which
carries the Saint's soul, appears when you pick up the Sixth House Goblet in Soul's Slumber, so that is where the
journal points.

Options (from a command prompt):
  --config PATH   the openmw.cfg to read (default: Documents/My Games/OpenMW/openmw.cfg)
  --out FOLDER    where to write (default: questData next to where it's run)
  --encoding NAME the content files' text encoding: win1252 (English and most), win1250 (Central European),
                  win1251 (Russian), gbk (Chinese). Default: the "encoding=" line of openmw.cfg, else win1252.
  --no-pause      don't wait for Enter at the end

Other languages: the text in the game's files (quest names, topics, places) is read in the encoding your openmw.cfg
names, so Russian, Polish, Chinese and other versions of the game come out right.

The questData it writes is in the same format as Quest Guider Lite's Quest Data Builder (the parts Wayfarer's
Journal reads), so it replaces it for the journal.
