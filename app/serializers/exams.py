from django.db import transaction
from rest_framework import serializers

from app.models.exams import Answer, Exam, Question
from app.services.answers import ensure_exam_question
from app.utils.options import normalize_options
from filesystem.models.models import ImageModel


# Exam serializers
class ExamSerializer(serializers.ModelSerializer):
    title = serializers.CharField(
        max_length=401,
        help_text=(
            "Enter the title portion only (up to 255 characters); subject and year "
            "are added automatically."
        ),
    )
    exam_type = serializers.ChoiceField(
        choices=Exam.Type.choices,
        default=Exam.Type.MCQ,
    )

    class Meta:
        model = Exam
        fields = (
            "id",
            "title",
            "subject",
            "institution",
            "subject_code",
            "set_code",
            "class_or_batch",
            "section",
            "exam_year",
            "exam_date",
            "exam_time",
            "exam_type",
            "marks",
            "question_count",
            "mcq_mark",
            "negative_marks",
            "created_by",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("created_by", "created_at", "updated_at")

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.exam_type != Exam.Type.MCQ:
            data.pop("negative_marks", None)
        return data

    @transaction.atomic
    def create(self, validated_data):
        title_entry = validated_data.pop("title")
        return Exam.objects.create(
            created_by=self.context["request"].user,
            title_entry=title_entry,
            **validated_data,
        )

    def validate(self, attrs):
        exam_type = attrs.get(
            "exam_type",
            self.instance.exam_type if self.instance is not None else Exam.Type.MCQ,
        )
        if exam_type != Exam.Type.MCQ:
            if "negative_marks" in attrs:
                raise serializers.ValidationError(
                    {"negative_marks": "This field is only valid for MCQ exams."}
                )
            if (
                self.instance is not None
                and "exam_type" in attrs
                and self.instance.negative_marks != 0
            ):
                raise serializers.ValidationError(
                    {
                        "negative_marks": (
                            "Set this to 0 before changing the exam type to CQ."
                        )
                    }
                )
        marks = attrs.get("marks")
        if marks is not None and marks <= 0:
            raise serializers.ValidationError({"marks": "Must be positive."})
        year_was_updated = "exam_year" in attrs
        date_was_updated = "exam_date" in attrs
        if self.instance is not None and year_was_updated and not date_was_updated:
            exam_year = attrs["exam_year"]
            if not exam_year.strip():
                raise serializers.ValidationError(
                    {"exam_year": "This field is required."}
                )
            try:
                year_number = int(exam_year)
            except ValueError as exc:
                raise serializers.ValidationError(
                    {"exam_year": "Enter a valid calendar year."}
                ) from exc
            if not 1 <= year_number <= 9999 or str(year_number) != exam_year:
                raise serializers.ValidationError(
                    {"exam_year": "Enter a valid calendar year."}
                )
            try:
                attrs["exam_date"] = self.instance.exam_date.replace(year=year_number)
            except ValueError as exc:
                raise serializers.ValidationError(
                    {
                        "exam_year": (
                            "The exam date cannot be moved to this year. "
                            "February 29 is only valid in leap years."
                        )
                    }
                ) from exc
        elif self.instance is not None and date_was_updated and not year_was_updated:
            attrs["exam_year"] = str(attrs["exam_date"].year)

        exam_year = attrs.get(
            "exam_year", self.instance.exam_year if self.instance is not None else ""
        )
        exam_date = attrs.get(
            "exam_date", self.instance.exam_date if self.instance is not None else None
        )
        if not exam_year.strip():
            raise serializers.ValidationError({"exam_year": "This field is required."})
        if exam_date is not None and exam_year != str(exam_date.year):
            raise serializers.ValidationError(
                {"exam_year": "Must match the year in exam_date."}
            )

        owner = self.context["request"].user
        existing = Exam.objects.filter(created_by=owner)
        if self.instance is not None:
            existing = existing.exclude(pk=self.instance.pk)
        title_entry = attrs.get(
            "title",
            self.instance.title_entry if self.instance is not None else "",
        )
        subject = attrs.get(
            "subject", self.instance.subject if self.instance is not None else ""
        )
        if len(title_entry) > 255:
            raise serializers.ValidationError(
                {"title": "The title portion must be 255 characters or fewer."}
            )
        generated_title = f"{subject}-{title_entry}-{exam_year}"
        if len(generated_title) > 401:
            raise serializers.ValidationError(
                {"title": "The generated title must be 401 characters or fewer."}
            )
        if existing.filter(title__iexact=generated_title).exists():
            raise serializers.ValidationError(
                {
                    "title": "You already have an exam with this subject, title, and year. Change the subject, title, or year to make it unique."
                }
            )
        return attrs

    @transaction.atomic
    def update(self, instance, validated_data):
        instance = Exam.objects.select_for_update().get(pk=instance.pk)
        if (
            (
                Question.objects.filter(exam=instance).exists()
                or instance.answers.exists()
            )
            and "exam_type" in validated_data
            and validated_data["exam_type"] != instance.exam_type
        ):
            raise serializers.ValidationError(
                "Exam type cannot change after questions have been added."
            )
        locked_fields = (
            "class_or_batch",
            "section",
            "institution",
            "exam_year",
            "exam_type",
            "marks",
            "question_count",
            "mcq_mark",
            "negative_marks",
        )
        if instance.batches.exists() and any(
            field in validated_data
            and validated_data[field] != getattr(instance, field)
            for field in locked_fields
        ):
            raise serializers.ValidationError(
                "Exam identity fields cannot change after scanning begins."
            )
        if (
            "question_count" in validated_data
            and validated_data["question_count"] != instance.question_count
            and instance.answers.exists()
        ):
            raise serializers.ValidationError(
                "Question count cannot change after answers have been entered."
            )
        instance.title_entry = validated_data.pop("title", instance.title_entry)
        for attribute, value in validated_data.items():
            setattr(instance, attribute, value)
        instance.save()
        return instance


class AnswerEntrySerializer(serializers.Serializer):
    question_number = serializers.IntegerField(
        min_value=1,
        help_text="The question number printed in the answer key.",
    )
    correct_options = serializers.ListField(
        child=serializers.CharField(min_length=1, max_length=32),
        allow_empty=False,
        help_text="Option labels such as A, ka, ko, ক, or 2; saved as A-J.",
    )


# Question serializers
class QuestionSerializer(serializers.ModelSerializer):
    question_images = serializers.PrimaryKeyRelatedField(
        queryset=ImageModel.objects.all(),
        many=True,
        required=False,
        allow_empty=True,
        help_text="Image IDs returned by POST /api/file/image/.",
    )
    question_image_urls = serializers.SerializerMethodField()
    options_count = serializers.IntegerField(
        min_value=2,
        max_value=10,
        required=False,
        default=4,
        help_text="Number of MCQ choices; defaults to 4 (A-D).",
    )
    allow_multiple = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Whether multiple choices may be selected.",
    )

    class Meta:
        model = Question
        fields = (
            "id",
            "exam",
            "question_images",
            "question_image_urls",
            "options_count",
            "allow_multiple",
        )

    def get_question_image_urls(self, obj):
        return [image.image.url for image in obj.question_images.all() if image.image]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.exam.exam_type != Exam.Type.MCQ:
            data.pop("options_count", None)
            data.pop("allow_multiple", None)
        return data

    def get_extra_kwargs(self):
        extra_kwargs = super().get_extra_kwargs()
        request = self.context.get("request")
        if self.instance is not None or getattr(request, "method", None) == "PATCH":
            extra_kwargs["exam"] = {"read_only": True}
        return extra_kwargs

    def validate_options_count(self, value):
        if not 2 <= value <= 10:
            raise serializers.ValidationError("options_count must be between 2 and 10.")
        return value

    def validate_exam(self, value):
        if value.created_by_id != self.context["request"].user.id:
            raise serializers.ValidationError("You cannot use another user's exam.")
        return value

    def validate_question_images(self, value):
        if any(
            image.created_by_id != self.context["request"].user.id for image in value
        ):
            raise serializers.ValidationError(
                "You can only use images that you uploaded."
            )
        return value

    def validate(self, attrs):
        question = self.instance
        if question is not None and "exam" in self.initial_data:
            raise serializers.ValidationError(
                {"exam": "The exam cannot be changed after question creation."}
            )
        exam = attrs.get("exam", question.exam if question is not None else None)
        if exam is not None and exam.exam_type != Exam.Type.MCQ:
            mcq_fields = ("options_count", "allow_multiple")
            supplied_fields = [
                field for field in mcq_fields if field in self.initial_data
            ]
            if supplied_fields:
                raise serializers.ValidationError(
                    {
                        field: "This field is only valid for MCQ exams."
                        for field in supplied_fields
                    }
                )
            for field in mcq_fields:
                attrs.pop(field, None)
        if question is not None:
            image_changed = "question_images" in attrs and sorted(
                image.pk for image in attrs["question_images"]
            ) != sorted(question.question_images.values_list("pk", flat=True))
            config_changed = any(
                attrs[field] != getattr(question, field)
                for field in ("options_count", "allow_multiple")
                if field in attrs
            )
            if question.exam.batches.exists() and (image_changed or config_changed):
                raise serializers.ValidationError(
                    "Question fields cannot change after scanning begins."
                )
            answers = Answer.objects.filter(exam=question.exam)
            if image_changed and answers.exists():
                raise serializers.ValidationError(
                    "Question images cannot change after answers are entered."
                )
            if answers.exists() and question.exam.exam_type == Exam.Type.MCQ:
                options_count = attrs.get("options_count", question.options_count)
                allow_multiple = attrs.get("allow_multiple", question.allow_multiple)
                allowed = {chr(ord("A") + index) for index in range(options_count)}
                if any(
                    not set(answer.correct_options).issubset(allowed)
                    or (not allow_multiple and len(answer.correct_options) > 1)
                    for answer in answers
                ):
                    raise serializers.ValidationError(
                        "Question changes would invalidate its answer key."
                    )
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        exam = Exam.objects.select_for_update().get(pk=validated_data["exam"].pk)
        if (
            Question.objects.filter(exam=exam).exists()
            or exam.batches.exists()
            or Answer.objects.filter(exam=exam).exists()
        ):
            raise serializers.ValidationError(
                "An exam can have only one question paper, and it cannot be added "
                "after scanning or answers have started."
            )
        validated_data["exam"] = exam
        return super().create(validated_data)

    @transaction.atomic
    def update(self, instance, validated_data):
        exam = Exam.objects.select_for_update().get(pk=instance.exam_id)
        instance = Question.objects.select_for_update().get(pk=instance.pk, exam=exam)
        new_images = validated_data.get("question_images")
        images_changed = new_images is not None and {
            image.pk for image in new_images
        } != set(instance.question_images.values_list("pk", flat=True))
        if images_changed and (
            exam.batches.exists() or Answer.objects.filter(exam=exam).exists()
        ):
            raise serializers.ValidationError(
                "Question images cannot change after answers are entered "
                "or scanning begins."
            )
        return super().update(instance, validated_data)


class QuestionPatchSerializer(QuestionSerializer):
    class Meta(QuestionSerializer.Meta):
        fields = (
            "id",
            "question_images",
            "question_image_urls",
            "options_count",
            "allow_multiple",
        )


# Answer serializers
class ExamAnswerSetSerializer(serializers.Serializer):
    answers = AnswerEntrySerializer(many=True, allow_empty=False)

    def validate(self, attrs):
        exam = self.context["exam"]
        if exam.exam_type != Exam.Type.MCQ:
            raise serializers.ValidationError(
                "Teacher answers are currently supported for MCQ exams only."
            )
        received_numbers = [item["question_number"] for item in attrs["answers"]]
        if len(received_numbers) != len(set(received_numbers)):
            raise serializers.ValidationError(
                {"answers": "Each question_number can appear only once."}
            )

        question = Question.objects.filter(exam=exam).first()
        if exam.question_count < 1:
            raise serializers.ValidationError(
                {"answers": "Set a positive question_count on the exam first."}
            )
        normalized_answers = []
        for item in attrs["answers"]:
            question_number = item["question_number"]
            if question_number > exam.question_count:
                raise serializers.ValidationError(
                    {"answers": f"Question {question_number} exceeds question_count."}
                )
            options, bad = normalize_options(item["correct_options"], for_answer=True)
            if bad or not options:
                raise serializers.ValidationError(
                    {
                        "answers": (
                            f"Question {question_number} has an unrecognised option."
                        )
                    }
                )
            if question is not None and not set(options).issubset(
                {chr(ord("A") + index) for index in range(question.options_count)}
            ):
                raise serializers.ValidationError(
                    {
                        "answers": (
                            f"Question {question_number} has an option outside its "
                            "configured options_count."
                        )
                    }
                )
            if (
                question is not None
                and not question.allow_multiple
                and len(options) > 1
            ):
                raise serializers.ValidationError(
                    {
                        "answers": (
                            f"Question {question_number} allows only one correct "
                            "option."
                        )
                    }
                )
            normalized_answers.append((question_number, options))

        attrs["normalized_answers"] = normalized_answers
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        exam = Exam.objects.select_for_update().get(pk=self.context["exam"].pk)
        user = self.context["request"].user
        normalized_answers = validated_data["normalized_answers"]
        if any(
            question_number > exam.question_count
            for question_number, _ in normalized_answers
        ):
            raise serializers.ValidationError(
                "One or more answers exceed the exam question_count."
            )
        question = Question.objects.select_for_update().filter(exam=exam).first()
        if question is not None:
            allowed = {chr(ord("A") + index) for index in range(question.options_count)}
            if any(
                not set(options).issubset(allowed)
                or (not question.allow_multiple and len(options) > 1)
                for _, options in normalized_answers
            ):
                raise serializers.ValidationError(
                    "One or more answers do not fit the exam question settings."
                )
        ensure_exam_question(exam, dict(normalized_answers))
        entries = []
        any_changed = False
        for question_number, options in normalized_answers:
            answer, created = Answer.objects.select_for_update().get_or_create(
                exam=exam,
                question_number=question_number,
                defaults={
                    "correct_options": options,
                    "source": Answer.Source.MANUAL,
                    "needs_review": False,
                    "review_candidates": [],
                    "updated_by": user,
                },
            )
            any_changed = any_changed or created
            if not created:
                changed = (
                    sorted(answer.correct_options) != options
                    or answer.needs_review
                    or bool(answer.review_candidates)
                )
                if changed:
                    any_changed = True
                    answer.correct_options = options
                    answer.source = Answer.Source.MANUAL_EDIT
                    answer.needs_review = False
                    answer.review_candidates = []
                    answer.updated_by = user
                    answer.save(
                        update_fields=(
                            "correct_options",
                            "source",
                            "needs_review",
                            "review_candidates",
                            "updated_by",
                            "updated_at",
                        )
                    )
            entries.append(answer)

        if any_changed and exam.batches.exists():
            from app.services.grading import regrade_exam

            regrade_exam(exam)
        return entries


class AnswerImageExtractionRequestSerializer(serializers.Serializer):
    image_id = serializers.PrimaryKeyRelatedField(
        queryset=ImageModel.objects.all(),
    )

    def validate_image_id(self, value):
        if value.created_by_id != self.context["request"].user.id:
            raise serializers.ValidationError(
                "You can only process an image that you uploaded."
            )
        return value


class SavedAnswerSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    exam = serializers.IntegerField(source="exam_id")
    question_number = serializers.IntegerField()
    correct_options = serializers.ListField(child=serializers.CharField())
    source = serializers.ChoiceField(choices=Answer.Source.choices, allow_null=True)
    needs_review = serializers.BooleanField()
    review_candidates = serializers.ListField(child=serializers.DictField())


class UnmatchedAnswerEntrySerializer(serializers.Serializer):
    view = serializers.CharField()
    question_number = serializers.CharField()
    option = serializers.CharField()


class AnswerConflictSerializer(serializers.Serializer):
    question_number = serializers.IntegerField()
    existing_options = serializers.ListField(child=serializers.CharField())
    extracted_options = serializers.ListField(child=serializers.CharField())


class ExamAnswersResponseSerializer(serializers.Serializer):
    exam = serializers.IntegerField()
    answers = SavedAnswerSerializer(many=True)


class AnswerExtractionResponseSerializer(serializers.Serializer):
    exam = serializers.IntegerField()
    source = serializers.ChoiceField(choices=("image",))
    requires_review = serializers.BooleanField()
    answers = SavedAnswerSerializer(many=True)
    unmatched_entries = UnmatchedAnswerEntrySerializer(many=True)
    conflicts = AnswerConflictSerializer(many=True)
    invalid_answers = serializers.ListField(child=serializers.JSONField())
