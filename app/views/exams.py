from django.db import transaction
from django.db.models import ProtectedError
from django.shortcuts import get_object_or_404
from django_filters.rest_framework import DjangoFilterBackend
from drf_yasg.utils import swagger_auto_schema
from rest_framework import filters, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle

from app.models.exams import Answer, Exam, Question
from app.serializers.exams import (
    AnswerExtractionResponseSerializer,
    AnswerImageExtractionRequestSerializer,
    ExamAnswerSetSerializer,
    ExamAnswersResponseSerializer,
    ExamSerializer,
    QuestionPatchSerializer,
    QuestionSerializer,
    SavedAnswerSerializer,
)
from app.services.ai_provider import (
    AIProviderError,
    ConfigurationError,
    SheetImageError,
    single_flight,
)
from app.services.answer_extraction import extract_answers_from_image
from app.services.answers import ensure_exam_question


# Exam views
class ExamView(viewsets.ModelViewSet):
    serializer_class = ExamSerializer
    http_method_names = ["get", "post", "patch", "delete"]
    swagger_tags = ["app_exams"]
    throttle_scope = None
    filter_backends = (DjangoFilterBackend, filters.SearchFilter)
    filterset_fields = (
        "subject",
        "class_or_batch",
        "section",
        "exam_year",
        "exam_date",
        "exam_type",
    )
    search_fields = ("title", "subject", "subject_code")

    def get_serializer_class(self):
        if self.action == "answers":
            if self.request.method == "GET":
                return ExamAnswersResponseSerializer
            return ExamAnswerSetSerializer
        if self.action == "extract_answers":
            return AnswerImageExtractionRequestSerializer
        return super().get_serializer_class()

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Exam.objects.none()
        return Exam.objects.filter(created_by=self.request.user)

    def destroy(self, request, *args, **kwargs):
        with transaction.atomic():
            exam = self.get_object()
            exam = get_object_or_404(
                self.filter_queryset(self.get_queryset()).select_for_update(),
                pk=exam.pk,
            )
            self.check_object_permissions(request, exam)
            if (
                Question.objects.filter(exam=exam).exists()
                or exam.answers.exists()
                or exam.batches.exists()
                or exam.results.exists()
            ):
                return Response(
                    {
                        "detail": (
                            "An exam with questions, scan batches, or results "
                            "cannot be deleted."
                        )
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            try:
                return super().destroy(request, *args, **kwargs)
            except ProtectedError:
                return Response(
                    {
                        "detail": (
                            "This exam cannot be deleted because related records "
                            "depend on it."
                        )
                    },
                    status=status.HTTP_409_CONFLICT,
                )

    @swagger_auto_schema(
        method="get",
        tags=["app_answers"],
        responses={200: ExamAnswersResponseSerializer},
    )
    @swagger_auto_schema(
        method="post",
        tags=["app_answers"],
        request_body=ExamAnswerSetSerializer,
        responses={200: ExamAnswersResponseSerializer},
        operation_description=(
            "Create or change answers. Send only the entries you want to add or "
            "change; omitted answers are left untouched. Posting an extracted answer "
            "confirms it. Processed sheets are re-graded when answers change."
        ),
    )
    @action(detail=True, methods=("get", "post"), url_path="answers")
    def answers(self, request, **kwargs):
        exam = self._get_exam_for_action(request, kwargs)
        if exam.exam_type != Exam.Type.MCQ:
            return Response(
                {
                    "detail": "Teacher answers are currently supported for MCQ exams only."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if request.method == "GET":
            return Response(self._answers_data(exam))

        serializer = self.get_serializer(
            data=request.data,
            context={**self.get_serializer_context(), "exam": exam},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(self._answers_data(exam))

    @swagger_auto_schema(
        method="post",
        tags=["app_answers"],
        request_body=AnswerImageExtractionRequestSerializer,
        responses={200: AnswerExtractionResponseSerializer},
    )
    @action(
        detail=True,
        methods=("post",),
        url_path="answers/extract",
        throttle_classes=[ScopedRateThrottle],
        throttle_scope="answers_extract",
    )
    def extract_answers(self, request, **kwargs):
        exam = self._get_exam_for_action(request, kwargs)
        if exam.exam_type != Exam.Type.MCQ:
            return Response(
                {"detail": "Image answer extraction is available for MCQ exams only."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if exam.question_count < 1:
            return Response(
                {"detail": "Set a positive question_count before extracting answers."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        image = serializer.validated_data["image_id"]
        with single_flight(f"answers-extract:{exam.pk}") as acquired:
            if not acquired:
                return Response(
                    {
                        "detail": (
                            "An answer extraction for this exam is already running. "
                            "Please wait for it to finish."
                        )
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            try:
                extraction = extract_answers_from_image(image)
            except ConfigurationError as exc:
                return Response(
                    {"detail": str(exc)},
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
            except SheetImageError as exc:
                return Response(
                    {"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST
                )
            except AIProviderError as exc:
                return Response({"detail": exc.detail}, status=exc.status_code)

        answers_by_number = {}
        invalid_answers = []
        for index, item in enumerate(extraction["answers"]):
            if not isinstance(item, dict):
                invalid_answers.append(
                    {"index": index, "reason": "Expected an object."}
                )
                continue
            number = item.get("question_number")
            options = item.get("correct_options")
            if not isinstance(number, int) or isinstance(number, bool) or number < 1:
                invalid_answers.append(
                    {"index": index, "reason": "Invalid question_number."}
                )
                continue
            candidates = item.get("review_candidates", [])
            if not isinstance(candidates, list):
                candidates = []
            if not isinstance(options, list) or not all(
                isinstance(option, str) for option in options
            ):
                invalid_answers.append(
                    {"question_number": number, "reason": "Invalid options list."}
                )
                continue
            if number > exam.question_count:
                invalid_answers.append(
                    {
                        "question_number": number,
                        "reason": "Question number exceeds exam question_count.",
                        "review_candidates": candidates,
                    }
                )
                continue
            needs_review = bool(item.get("needs_review"))
            if not options and not needs_review:
                invalid_answers.append(
                    {
                        "question_number": number,
                        "reason": "An unclear answer was not marked for review.",
                    }
                )
                needs_review = True
            answers_by_number[number] = {
                "question_number": number,
                "correct_options": options,
                "needs_review": needs_review,
                "review_candidates": candidates,
            }

        unmatched_entries = extraction.get("unmatched_entries", [])
        if not isinstance(unmatched_entries, list):
            unmatched_entries = []
        force_review = bool(invalid_answers or unmatched_entries)
        for number in range(1, exam.question_count + 1):
            if number not in answers_by_number:
                answers_by_number[number] = {
                    "question_number": number,
                    "correct_options": [],
                    "needs_review": True,
                    "review_candidates": [],
                }
        if force_review:
            for answer_data in answers_by_number.values():
                answer_data["needs_review"] = True

        saved_answers = []
        conflicts = []
        with transaction.atomic():
            exam = Exam.objects.select_for_update().get(pk=exam.pk)
            question = Question.objects.select_for_update().filter(exam=exam).first()
            accepted_answers = []
            for extracted_answer in sorted(
                answers_by_number.values(), key=lambda item: item["question_number"]
            ):
                number = extracted_answer["question_number"]
                options = extracted_answer["correct_options"]
                needs_review = extracted_answer["needs_review"]
                if question is not None and options:
                    allowed = {
                        chr(ord("A") + index) for index in range(question.options_count)
                    }
                    if not set(options).issubset(allowed) or (
                        len(options) > 1 and not question.allow_multiple
                    ):
                        invalid_answers.append(
                            {
                                "question_number": number,
                                "review_candidates": extracted_answer[
                                    "review_candidates"
                                ],
                                "reason": (
                                    "Does not fit this question's options setting."
                                ),
                            }
                        )
                        extracted_answer["correct_options"] = []
                        extracted_answer["needs_review"] = True
                accepted_answers.append(extracted_answer)

            if any(item["correct_options"] for item in accepted_answers):
                ensure_exam_question(
                    exam,
                    {
                        item["question_number"]: item["correct_options"]
                        for item in accepted_answers
                        if item["correct_options"]
                    },
                )
            for extracted_answer in accepted_answers:
                number = extracted_answer["question_number"]
                options = extracted_answer["correct_options"]
                needs_review = extracted_answer["needs_review"]
                candidates = extracted_answer["review_candidates"]
                answer = (
                    Answer.objects.select_for_update()
                    .filter(exam=exam, question_number=number)
                    .first()
                )
                if answer is None:
                    answer = Answer.objects.create(
                        exam=exam,
                        question_number=number,
                        correct_options=options,
                        source=Answer.Source.SCANNED,
                        needs_review=True,
                        review_candidates=candidates,
                        updated_by=request.user,
                    )
                elif answer.needs_review:
                    answer.correct_options = options
                    answer.source = Answer.Source.SCANNED
                    answer.confidence = None
                    answer.review_candidates = candidates
                    answer.updated_by = request.user
                    answer.save(
                        update_fields=(
                            "correct_options",
                            "source",
                            "confidence",
                            "review_candidates",
                            "updated_by",
                            "updated_at",
                        )
                    )
                else:
                    if not needs_review and sorted(answer.correct_options) != options:
                        conflicts.append(
                            {
                                "question_number": number,
                                "existing_options": sorted(answer.correct_options),
                                "extracted_options": options,
                            }
                        )
                    if force_review:
                        answer.needs_review = True
                        if candidates:
                            answer.review_candidates = candidates
                        answer.updated_by = request.user
                        answer.save(
                            update_fields=(
                                "needs_review",
                                "review_candidates",
                                "updated_by",
                                "updated_at",
                            )
                        )
                saved_answers.append(answer)

        return Response(
            {
                "exam": exam.pk,
                "source": "image",
                "requires_review": bool(invalid_answers)
                or bool(conflicts)
                or bool(unmatched_entries)
                or any(answer.needs_review for answer in saved_answers),
                "answers": SavedAnswerSerializer(saved_answers, many=True).data,
                "conflicts": conflicts,
                "invalid_answers": invalid_answers,
                "unmatched_entries": unmatched_entries,
            }
        )

    def _get_exam_for_action(self, request, kwargs):
        exam = get_object_or_404(
            self.filter_queryset(self.get_queryset()),
            pk=kwargs["pk"],
        )
        self.check_object_permissions(request, exam)
        return exam

    @staticmethod
    def _answers_data(exam):
        answers = Answer.objects.filter(exam=exam).order_by("question_number")
        return {
            "exam": exam.pk,
            "answers": SavedAnswerSerializer(answers, many=True).data,
        }


# Question views
class QuestionView(viewsets.ModelViewSet):
    serializer_class = QuestionSerializer
    http_method_names = ["get", "post", "patch", "delete"]
    swagger_tags = ["app_questions"]
    filterset_fields = ("exam",)

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Question.objects.none()
        return (
            Question.objects.filter(exam__created_by=self.request.user)
            .select_related("exam")
            .prefetch_related("question_images")
        )

    @swagger_auto_schema(request_body=QuestionPatchSerializer)
    def partial_update(self, request, *args, **kwargs):
        return super().partial_update(request, *args, **kwargs)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        question = self.get_object()
        exam = Exam.objects.select_for_update().get(pk=question.exam_id)
        if exam.batches.exists():
            return Response(
                {"detail": "Questions cannot be deleted after scanning begins."},
                status=status.HTTP_409_CONFLICT,
            )
        if Answer.objects.filter(exam=exam).exists():
            return Response(
                {"detail": "Questions with saved answers cannot be deleted."},
                status=status.HTTP_409_CONFLICT,
            )
        return super().destroy(request, *args, **kwargs)
