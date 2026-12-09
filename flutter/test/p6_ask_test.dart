import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:go_router/go_router.dart';
import 'package:remori/app.dart';
import 'package:remori/core/api/api_client.dart';
import 'package:remori/core/api/api_failure.dart';
import 'package:remori/core/l10n/app_localizations.dart';
import 'package:remori/core/l10n/locale_providers.dart';
import 'package:remori/core/router/remori_router.dart';
import 'package:remori/core/router/remori_routes.dart';
import 'package:remori/core/theme/remori_theme.dart';
import 'package:remori/features/patient_journal/domain/patient_journal_data.dart';
import 'package:remori/features/patient_journal/presentation/patient_journal_providers.dart';
import 'package:remori/features/patient_today/data/ask_repository.dart';
import 'package:remori/features/patient_today/data/speech_input.dart';
import 'package:remori/features/patient_today/domain/patient_today_data.dart';
import 'package:remori/features/patient_today/presentation/ask_providers.dart';
import 'package:remori/features/patient_today/presentation/p6_ask_screen.dart';
import 'package:remori/features/patient_today/presentation/patient_today_providers.dart';

const scope = ('patient-1', 'device-1');
const journalKey = (scope, '2026-12-09', 'Africa/Cairo');

class FakeSpeech implements SpeechInput {
  bool available = true, stopped = false;
  String? locale;
  void Function(String words, bool done)? words;
  void Function()? ended;

  @override
  Future<bool> listen({
    required String localeId,
    required void Function(String words, bool done) onWords,
    required void Function() onStopped,
  }) async {
    locale = localeId;
    words = onWords;
    ended = onStopped;
    return available;
  }

  @override
  Future<void> stop() async {
    stopped = true;
  }

  @override
  void dispose() {}
}

class FakeAsk implements AskRepository {
  FakeAsk(this.reply);
  final Object reply; // the answer text, or the failure to throw
  final asked = <String>[];
  Completer<void>? gate;

  @override
  ApiClient get client => throw UnimplementedError();

  @override
  PatientTodayKey get key => scope;

  @override
  Future<AskAnswer> ask(String question) async {
    asked.add(question);
    await gate?.future;
    if (reply case final Exception failure) throw failure;
    return AskAnswer(
      question: question,
      answer: reply as String,
      sourceEventIds: const ['photo-not-cached', 'talk'],
    );
  }

  @override
  void dispose() {}
}

class FakeRefresh extends PatientJournalRefresh {
  static int calls = 0;

  @override
  PatientJournalRefreshState build() => const PatientJournalRefreshState();

  @override
  Future<void> refresh({bool resetFailures = true}) async {
    calls++;
  }
}

Future<void> pumpP6(
  WidgetTester tester, {
  required String language,
  required FakeSpeech speech,
  required FakeAsk ask,
}) async {
  final container = ProviderContainer(
    overrides: [
      patientTodayKeyProvider.overrideWithValue(scope),
      speechInputProvider.overrideWithValue(speech),
      askRepositoryProvider(scope).overrideWithValue(ask),
      patientJournalKeyProvider.overrideWithValue(journalKey),
      patientJournalDataProvider.overrideWith(
        (ref) => Stream.value(
          PatientJournalData(
            entries: [
              JournalEntry(
                id: 'talk',
                type: 'conversation_segment',
                source: '',
                occurredAt: DateTime.parse('2026-12-09T07:20:00Z'),
              ),
            ],
          ),
        ),
      ),
      patientJournalRefreshProvider.overrideWith(FakeRefresh.new),
    ],
  );
  addTearDown(container.dispose);
  final router = GoRouter(
    initialLocation: '/ask',
    routes: [
      GoRoute(
        path: '/',
        name: RemoriScreen.p1.name,
        builder: (_, _) => const Text('p1'),
      ),
      GoRoute(
        path: '/ask',
        builder: (_, _) => const Scaffold(body: P6AskScreen()),
      ),
    ],
  );
  await tester.pumpWidget(
    UncontrolledProviderScope(
      container: container,
      child: MaterialApp.router(
        locale: Locale(language),
        localizationsDelegates: AppLocalizations.localizationsDelegates,
        supportedLocales: AppLocalizations.supportedLocales,
        routerConfig: router,
      ),
    ),
  );
  await tester.pumpAndSettle();
}

void main() {
  for (final language in ['en', 'ar']) {
    final s = lookupAppLocalizations(Locale(language));

    testWidgets(
      'P6 $language opens from every patient tab and returns with Back',
      (tester) async {
        tester.view.physicalSize = const Size(320, 844);
        tester.view.devicePixelRatio = 1;
        tester.platformDispatcher.textScaleFactorTestValue = 2;
        addTearDown(tester.view.resetPhysicalSize);
        addTearDown(tester.view.resetDevicePixelRatio);
        addTearDown(tester.platformDispatcher.clearTextScaleFactorTestValue);
        final defaults = ProviderContainer();
        final builders = defaults.read(screenBuildersProvider);
        defaults.dispose();
        final container = ProviderContainer(
          overrides: [
            appLocaleProvider.overrideWithValue(Locale(language)),
            routeAccessProvider.overrideWithValue(
              const RouteAccess(
                devicePaired: true,
                entryMode: RemoriMode.patient,
              ),
            ),
            speechInputProvider.overrideWithValue(FakeSpeech()),
            screenBuildersProvider.overrideWithValue({
              ...builders,
              for (final screen in [
                RemoriScreen.p1,
                RemoriScreen.p2,
                RemoriScreen.p4,
                RemoriScreen.p7,
              ])
                screen: (_, _) => Text(screen.name),
            }),
          ],
        );
        addTearDown(container.dispose);
        await tester.pumpWidget(
          UncontrolledProviderScope(
            container: container,
            child: const RemoriApp(),
          ),
        );
        await tester.pumpAndSettle();
        final router = container.read(remoriRouterProvider);
        for (final screen in [
          RemoriScreen.p1,
          RemoriScreen.p2,
          RemoriScreen.p4,
          RemoriScreen.p7,
        ]) {
          router.goNamed(screen.name);
          await tester.pumpAndSettle();
          await tester.tap(find.byIcon(Icons.mic_none));
          await tester.pumpAndSettle();
          expect(find.byType(P6AskScreen), findsOneWidget);
          expect(
            tester.widget<TextField>(find.byType(TextField)).enabled,
            true,
          );
          expect(tester.takeException(), isNull);
          await tester.tap(find.byType(TextButton));
          await tester.pumpAndSettle();
          expect(find.text(screen.name), findsOneWidget);
          expect(router.canPop(), false);
          await tester.tap(find.byIcon(Icons.mic_none));
          await tester.pumpAndSettle();
          await tester.binding.handlePopRoute();
          await tester.pumpAndSettle();
          expect(find.text(screen.name), findsOneWidget);
        }
      },
    );

    testWidgets('P6 $language: a typed question gets its answer and source', (
      tester,
    ) async {
      FakeRefresh.calls = 0;
      final ask = FakeAsk('Your keys are on the kitchen table.')
        ..gate = Completer();
      await pumpP6(tester, language: language, speech: FakeSpeech(), ask: ask);
      await tester.enterText(find.byType(TextField), 'Where are my keys?');
      await tester.testTextInput.receiveAction(TextInputAction.send);
      await tester.pump();
      // while the memory is searched: the question, a soft "looking" line
      expect(find.text(s.askThinking), findsOneWidget);
      expect(find.text('Where are my keys?'), findsOneWidget);
      expect(tester.widget<TextField>(find.byType(TextField)).enabled, false);
      ask.gate!.complete();
      await tester.pumpAndSettle();
      expect(ask.asked, ['Where are my keys?']);
      expect(find.text('Your keys are on the kitchen table.'), findsOneWidget);
      expect(find.text('Where are my keys?'), findsOneWidget);
      // the first source the phone has cached: the 9:20 conversation
      expect(
        find.text(
          language == 'en'
              ? 'A conversation at 9:20 AM'
              : 'محادثة الساعة ٩:٢٠ ص',
        ),
        findsOneWidget,
      );
      // one source wasn't cached yet: My Day is refreshed once
      expect(FakeRefresh.calls, 1);
      expect(tester.takeException(), isNull);
    });

    testWidgets('P6 $language: spoken words fill the field and are asked', (
      tester,
    ) async {
      final speech = FakeSpeech(), ask = FakeAsk('On the kitchen table.');
      await pumpP6(tester, language: language, speech: speech, ask: ask);
      await tester.tap(find.byIcon(Icons.mic_none));
      await tester.pump();
      expect(speech.locale, language == 'ar' ? 'ar_EG' : 'en_US');
      expect(find.text(s.askListening), findsOneWidget);
      speech.words!('where are', false);
      await tester.pump();
      expect(
        tester.widget<TextField>(find.byType(TextField)).controller!.text,
        'where are',
      );
      expect(ask.asked, isEmpty);
      speech.words!('where are my keys', true);
      await tester.pumpAndSettle();
      expect(ask.asked, ['where are my keys']);
      expect(find.text('On the kitchen table.'), findsOneWidget);
      expect(
        tester.widget<TextField>(find.byType(TextField)).controller!.text,
        '',
      );
    });

    testWidgets('P6 $language: tapping again stops and asks what was heard', (
      tester,
    ) async {
      final speech = FakeSpeech(), ask = FakeAsk('On the kitchen table.');
      await pumpP6(tester, language: language, speech: speech, ask: ask);
      await tester.tap(find.byIcon(Icons.mic_none));
      await tester.pump();
      speech.words!('my keys', false);
      await tester.pump();
      await tester.tap(find.byIcon(Icons.mic));
      await tester.pump();
      expect(speech.stopped, true);
      speech.ended!();
      await tester.pumpAndSettle();
      expect(ask.asked, ['my keys']);
    });

    testWidgets('P6 $language: no microphone is a soft message', (
      tester,
    ) async {
      final speech = FakeSpeech()..available = false;
      await pumpP6(
        tester,
        language: language,
        speech: speech,
        ask: FakeAsk(''),
      );
      await tester.tap(find.byIcon(Icons.mic_none));
      await tester.pumpAndSettle();
      expect(find.text(s.askNoMic), findsOneWidget);
      expect(tester.widget<TextField>(find.byType(TextField)).enabled, true);
    });

    testWidgets('P6 $language: a failed answer is a soft try-again', (
      tester,
    ) async {
      final ask = FakeAsk(ApiFailure(ApiFailureKind.network));
      await pumpP6(tester, language: language, speech: FakeSpeech(), ask: ask);
      await tester.enterText(find.byType(TextField), 'Who came today?');
      await tester.testTextInput.receiveAction(TextInputAction.send);
      await tester.pumpAndSettle();
      expect(find.text(s.askFailed), findsOneWidget);
      expect(find.text('Who came today?'), findsOneWidget);
      expect(tester.widget<TextField>(find.byType(TextField)).enabled, true);
    });
  }
}
