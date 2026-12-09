import 'package:dio/dio.dart';

import '../../../core/api/api_client.dart';
import '../../../core/api/api_failure.dart';
import '../domain/patient_today_data.dart';

/// One answered question (P6): what was asked, the answer, and the journal
/// events the answer used, best first.
class AskAnswer {
  const AskAnswer({
    required this.question,
    required this.answer,
    required this.sourceEventIds,
  });
  final String question, answer;
  final List<String> sourceEventIds;
}

/// `POST /patients/{id}/assist` with the patient phone's device token (spec
/// §7.2, D45). Questions are never stored or logged on the phone.
class AskRepository {
  AskRepository(this.client, this.key);
  final ApiClient client;
  final PatientTodayKey key;
  final _cancel = CancelToken();

  void dispose() => _cancel.cancel();

  Future<AskAnswer> ask(String question) async {
    final response = await client.request<dynamic>(
      '/patients/${key.$1}/assist',
      credential: ApiCredential.device,
      method: 'POST',
      data: {'question': question},
      cancelToken: _cancel,
    );
    final body = response.data;
    final answer = body is Map ? body['answer'] : null;
    final sources = body is Map ? body['source_event_ids'] : null;
    if (response.statusCode != 200 ||
        answer is! String ||
        answer.trim().isEmpty ||
        sources is! List ||
        sources.any((id) => id is! String)) {
      throw ApiFailure(ApiFailureKind.invalidResponse);
    }
    return AskAnswer(
      question: question,
      answer: answer.trim(),
      sourceEventIds: List.unmodifiable(sources.cast<String>()),
    );
  }
}
