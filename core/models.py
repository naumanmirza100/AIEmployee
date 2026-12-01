from django.db import models
from django.contrib.auth.models import User
from django.utils import timezone
from django.db.models.signals import post_save
from django.dispatch import receiver


# ---------------------------------------------------------------------------
# Agent catalogue helpers
#
# These resolve the agent list from the `Agent` table (defined further down).
# They're declared up here because model class bodies above that definition
# reference them in `choices=`; the lookup itself only runs at call time, so the
# forward reference to Agent is safe.
# ---------------------------------------------------------------------------

try:                                    # Django 5.0+: a choices value of this kind is left lazy, not turned into a list
    from django.utils.choices import BaseChoiceIterator as _ChoicesBase
except ImportError:                     # Django 4.2, the pinned version: a plain iterable is kept as it is
    _ChoicesBase = object


class _LazyAgentChoices(_ChoicesBase):
    """A lazily-resolved, list-like `choices` value backed by the Agent table.

    Ready for Django 5 (24 Nov 2026, the test report): Django 5 turns a field's `choices` into a plain list when the
    model loads, unless it is a BaseChoiceIterator, so this one was read once, while the Agent table was empty, and
    stayed [].

    Django 5.0 accepts a callable for `choices`; this project is on 4.2, which
    requires an *iterable*. So instead of a plain list (frozen at import — the
    very coupling this table removes) we hand Django an object that re-queries on
    every iteration. Adding an Agent row therefore updates validation and admin
    dropdowns with no code change and no migration.

    Yields [] when the table isn't queryable yet (fresh DB during `migrate`, where
    models import before their own migration has run).
    """

    def __init__(self, purchasable_only=False):
        self.purchasable_only = purchasable_only

    def _pairs(self):
        try:
            qs = Agent.objects.filter(is_active=True)
            if self.purchasable_only:
                qs = qs.filter(is_purchasable=True)
            return [(a.slug, a.name) for a in qs]
        except Exception:
            return []

    def __iter__(self):
        return iter(self._pairs())

    def __len__(self):
        return len(self._pairs())

    def __getitem__(self, i):
        return self._pairs()[i]

    def __contains__(self, item):
        return item in self._pairs()

    def __bool__(self):
        return bool(self._pairs())

    def __eq__(self, other):
        # Django's migration autodetector compares `choices` between states. Always
        # comparing equal keeps a new agent row from generating a no-op migration.
        return True if isinstance(other, (_LazyAgentChoices, list)) else NotImplemented

    def __hash__(self):
        return hash('_LazyAgentChoices')

    def deconstruct(self):
        # Serialised into migrations as a plain empty list: the real values live in
        # the DB, and freezing a snapshot into migration files would defeat the point.
        return ('builtins.list', [], {})

    def __repr__(self):
        return repr(self._pairs())


get_agent_choices = _LazyAgentChoices()
get_purchasable_agent_choices = _LazyAgentChoices(purchasable_only=True)


class AgentSlugField(models.CharField):
    """An agent's slug, offered from the Agent table, with the choices kept out of migrations.

    Django's `Field.deconstruct()` turns any iterable `choices` into a plain list, so
    the lazy choices above were frozen into each migration as the agents of that day,
    and `__eq__` / `deconstruct` on the lazy object never came into play. One more
    Agent row (CRM Sync on the live site, 24 Oct 2026) then looked like a model
    change, and the deploy's `makemigrations --check` stopped every release. Choices
    change no column, so they are left out and the field migrates as a CharField.
    """

    def deconstruct(self):
        name, _path, args, kwargs = super().deconstruct()
        kwargs.pop('choices', None)
        return name, 'django.db.models.CharField', args, kwargs


class Industry(models.Model):
    """Industry categories for projects"""
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, unique=True)
    category = models.CharField(max_length=100)
    description = models.TextField()
    icon = models.CharField(max_length=100, blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        verbose_name_plural = 'Industries'
        ordering = ['name']
    
    def __str__(self):
        return self.name


class Project(models.Model):
    """Project model for managing projects"""
    PRIORITY_CHOICES = [
        ('low', 'Low'),
        ('medium', 'Medium'),
        ('high', 'High'),
        ('urgent', 'Urgent'),
    ]
    
    STATUS_CHOICES = [
        ('planning', 'Planning'),
        ('active', 'Active'),
        ('on_hold', 'On Hold'),
        ('completed', 'Completed'),
        ('cancelled', 'Cancelled'),
        ('draft', 'Draft'),
        ('posted', 'Posted'),
        ('in_progress', 'In Progress'),
        ('review', 'Review'),
    ]
    
    PROJECT_TYPE_CHOICES = [
        ('website', 'Website'),
        ('mobile_app', 'Mobile App'),
        ('web_app', 'Web Application'),
        ('ai_bot', 'AI Bot'),
        ('integration', 'Integration'),
        ('marketing', 'Marketing'),
        ('database', 'Database'),
        ('consulting', 'Consulting'),
        ('ai_system', 'AI System'),
    ]
    
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    owner = models.ForeignKey(User, on_delete=models.CASCADE, related_name='owned_projects')
    # Additional fields from payPerProject
    project_manager = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='managed_projects')
    company = models.ForeignKey('Company', on_delete=models.SET_NULL, null=True, blank=True, related_name='company_projects', help_text='Company that owns this project')
    created_by_company_user = models.ForeignKey('CompanyUser', on_delete=models.SET_NULL, null=True, blank=True, related_name='created_projects', help_text='Company user who created this project')
    industry = models.ForeignKey(Industry, on_delete=models.SET_NULL, null=True, blank=True, related_name='projects')
    project_type = models.CharField(max_length=50, choices=PROJECT_TYPE_CHOICES, default='web_app')
    budget_min = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    budget_max = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    deadline = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='planning')
    priority = models.CharField(max_length=10, choices=PRIORITY_CHOICES, default='medium')
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    # A hash of the document or description Project Pilot made the project from, so the same one coming again
    # is recognised (project_manager_agent/pilot_duplicates.py). Empty for projects made by hand.
    source_fingerprint = models.CharField(max_length=64, blank=True, default='', db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            # The company dashboards' exact query shape:
            # filter(created_by_company_user=...).order_by('-created_at').
            models.Index(fields=['created_by_company_user', '-created_at'],
                         name='proj_creator_created_idx'),
            models.Index(fields=['company', 'status'], name='proj_company_status_idx'),
        ]
        constraints = [
            # Already rejected by create_project_manual and update_company_project;
            # the Project Pilot paths skipped the check, so the DB now enforces it
            # everywhere. NULLs pass (a CHECK on NULL is not false).
            models.CheckConstraint(
                check=models.Q(budget_min__isnull=True) | models.Q(budget_max__isnull=True)
                      | models.Q(budget_min__lte=models.F('budget_max')),
                name='proj_budget_min_lte_max',
            ),
        ]

    def __str__(self):
        return self.name

    @property
    def effective_deadline(self):
        """
        Canonical end / due date for the project.

        The model historically carried both `end_date` and `deadline`. They have
        been collapsed into a single user-facing field (`deadline`). New writes
        mirror the value into both columns, but legacy rows may still have only
        one of them populated. Always read through this property to tolerate
        both shapes.
        """
        return self.deadline or self.end_date


class Task(models.Model):
    """Task model for managing individual tasks"""
    PRIORITY_CHOICES = [
        ('low', 'Low'),
        ('medium', 'Medium'),
        ('high', 'High'),
    ]
    
    STATUS_CHOICES = [
        ('todo', 'To Do'),
        ('in_progress', 'In Progress'),
        ('review', 'Review'),
        ('done', 'Done'),
        ('blocked', 'Blocked'),
    ]
    
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='tasks')
    assignee = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='assigned_tasks')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='todo')
    priority = models.CharField(max_length=10, choices=PRIORITY_CHOICES, default='medium')
    due_date = models.DateTimeField(null=True, blank=True)
    estimated_hours = models.FloatField(null=True, blank=True)
    actual_hours = models.FloatField(null=True, blank=True)
    progress_percentage = models.IntegerField(null=True, blank=True, default=None, help_text="Manual progress percentage (0-100)")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    blocker_reason = models.TextField(blank=True, null=True, help_text="Reason why task is blocked")
    ai_reasoning = models.TextField(blank=True, null=True, help_text="AI-generated reasoning and implementation suggestions for this task")
    
    # Dependencies
    depends_on = models.ManyToManyField('self', symmetrical=False, blank=True, related_name='dependent_tasks')
    tags = models.ManyToManyField('TaskTag', blank=True, related_name='tasks')
    
    class Meta:
        ordering = ['priority', 'due_date', 'created_at']
        indexes = [
            models.Index(fields=['project', 'status'], name='task_project_status_idx'),
            models.Index(fields=['assignee', 'status'], name='task_assignee_status_idx'),
            models.Index(fields=['project', 'due_date'], name='task_project_due_idx'),
        ]
        constraints = [
            # The only write path (user_tasks.update_task_progress) already
            # rejects values outside 0-100; this makes the DB agree.
            models.CheckConstraint(
                check=models.Q(progress_percentage__isnull=True)
                      | models.Q(progress_percentage__gte=0, progress_percentage__lte=100),
                name='task_progress_0_100',
            ),
        ]
    
    def __str__(self):
        return f"{self.title} - {self.project.name}"
    
    def mark_complete(self):
        """Mark task as complete"""
        self.status = 'done'
        self.completed_at = timezone.now()
        self.save()


class TaskRecurrence(models.Model):
    """
    Recurring task template (T-F2).
    A TaskRecurrence is attached to a "template" Task. When `next_run_date` is
    reached, the Celery beat task generates a fresh Task that clones the
    template's title/description/project/assignee/priority and sets due_date to
    the run date. The template itself is never modified.
    """
    FREQUENCY_CHOICES = [
        ('daily', 'Daily'),
        ('weekly', 'Weekly'),
        ('monthly', 'Monthly'),
    ]

    template_task = models.OneToOneField(
        'Task', on_delete=models.CASCADE, related_name='recurrence',
        help_text='The task that future occurrences are cloned from.'
    )
    frequency = models.CharField(max_length=20, choices=FREQUENCY_CHOICES, default='weekly')
    interval = models.PositiveIntegerField(default=1, help_text='Every N days/weeks/months.')
    weekdays = models.CharField(
        max_length=32, blank=True, default='',
        help_text='Weekly only. Comma-separated weekday indices, Monday=0..Sunday=6. Empty = every day of the chosen interval.'
    )
    starts_on = models.DateField(help_text='Date of the first occurrence.')
    ends_on = models.DateField(null=True, blank=True, help_text='Optional cutoff. No occurrences are generated past this date.')
    max_occurrences = models.PositiveIntegerField(null=True, blank=True, help_text='Optional cap on number of generated tasks.')
    count_generated = models.PositiveIntegerField(default=0)
    last_generated_on = models.DateField(null=True, blank=True)
    next_run_date = models.DateField(help_text='Date of the next planned occurrence.')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Recurrence({self.frequency}/{self.interval}) for {self.template_task_id}"


class Subtask(models.Model):
    """Subtask model for breaking down tasks into smaller actionable items"""
    STATUS_CHOICES = [
        ('todo', 'To Do'),
        ('in_progress', 'In Progress'),
        ('done', 'Done'),
    ]
    
    title = models.CharField(max_length=300)
    description = models.TextField(blank=True, help_text="Detailed explanation of what needs to be done")
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name='subtasks')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='todo')
    order = models.IntegerField(default=0, help_text="Order/sequence of subtask within the task")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    
    class Meta:
        ordering = ['order', 'created_at']
        verbose_name = 'Subtask'
        verbose_name_plural = 'Subtasks'
    
    def __str__(self):
        return f"{self.title} - {self.task.title}"
    
    def mark_complete(self):
        """Mark subtask as complete"""
        self.status = 'done'
        self.completed_at = timezone.now()
        self.save()


class TeamMember(models.Model):
    """Team member model for project teams"""
    ROLE_CHOICES = [
        ('owner', 'Owner'),
        ('manager', 'Manager'),
        ('member', 'Member'),
        ('viewer', 'Viewer'),
    ]
    
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='team_memberships')
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='team_members')
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default='member')
    joined_at = models.DateTimeField(auto_now_add=True)
    # Additional field from payPerProject
    removed_at = models.DateTimeField(null=True, blank=True)
    
    class Meta:
        unique_together = ['user', 'project']
    
    def __str__(self):
        return f"{self.user.username} - {self.project.name}"


class Meeting(models.Model):
    """Meeting model for storing meeting information"""
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='meetings', null=True, blank=True)
    organizer = models.ForeignKey(User, on_delete=models.CASCADE, related_name='organized_meetings')
    participants = models.ManyToManyField(User, related_name='meetings')
    scheduled_at = models.DateTimeField()
    duration_minutes = models.IntegerField(default=60)
    notes = models.TextField(blank=True)
    transcript = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-scheduled_at']
    
    def __str__(self):
        return f"{self.title} - {self.scheduled_at}"


class CalendarBlock(models.Model):
    """One employee's busy time, whichever agent booked it.

    The PM, HR and Frontline agents each keep meetings in their own tables and
    used to check for clashes only in their own table, so two agents could book
    the same person for the same slot. Every booked person now also gets a row
    here, and all three agents check this one table before booking.

    Rows are derived data: `core.scheduling.sync` rewrites a meeting's rows
    whenever the meeting or its attendees change, and a nightly job rebuilds
    them from the meeting tables. Never edit them by hand.

    Only company members with a login (see `core.tenancy.members_of`) get rows.
    """
    SOURCE_CHOICES = [
        ('pm', 'Project Manager'),
        ('hr', 'HR'),
        ('frontline', 'Frontline'),
        ('recruitment', 'Recruitment interview'),
        ('leave', 'Approved leave'),
        ('sdr', 'Sales call'),
        ('exec', 'Executive meeting'),
        # Busy time from the person's own Google or Outlook calendar (core/personal_calendars.py): its times only,
        # private, titled "Busy". source_id is a hash of the event's id there.
        ('personal', 'Own calendar'),
    ]
    ROLE_CHOICES = [
        ('organizer', 'Organizer'),
        ('participant', 'Participant'),
    ]

    company = models.ForeignKey('Company', on_delete=models.CASCADE, related_name='calendar_blocks')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='calendar_blocks')
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES)
    source_id = models.PositiveBigIntegerField(help_text="Primary key of the meeting in the source agent's table.")
    role = models.CharField(max_length=12, choices=ROLE_CHOICES, default='participant')
    response = models.CharField(max_length=20, blank=True, default='',
                                help_text='pending / accepted / counter_proposed / scheduled. '
                                          'Shown in clash messages; every stored row counts as busy.')
    title = models.CharField(max_length=255, blank=True, default='')
    is_private = models.BooleanField(default=False,
                                     help_text='Hide the title from other agents (HR exit interviews etc.).')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'core'
        indexes = [
            # Clash checks filter on user + "ends after the slot starts", which
            # skips a person's past meetings without reading them.
            models.Index(fields=['user', 'ends_at'], name='calblock_user_end_idx'),
            models.Index(fields=['company', 'starts_at'], name='calblock_company_start_idx'),
        ]
        constraints = [
            models.UniqueConstraint(fields=['source', 'source_id', 'user'], name='calblock_unique'),
            models.CheckConstraint(check=models.Q(ends_at__gt=models.F('starts_at')),
                                   name='calblock_ends_after_start'),
        ]

    def __str__(self):
        return f"{self.user_id} busy {self.starts_at:%Y-%m-%d %H:%M} ({self.source}#{self.source_id})"


class ActionItem(models.Model):
    """Action items from meetings"""
    STATUS_CHOICES = [
        ('open', 'Open'),
        ('in_progress', 'In Progress'),
        ('completed', 'Completed'),
        ('cancelled', 'Cancelled'),
    ]
    
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    meeting = models.ForeignKey(Meeting, on_delete=models.CASCADE, related_name='action_items', null=True, blank=True)
    task = models.ForeignKey(Task, on_delete=models.SET_NULL, null=True, blank=True, related_name='action_items')
    assignee = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='action_items')
    due_date = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='open')
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    
    def __str__(self):
        return self.title


class Workflow(models.Model):
    """Workflow/SOP model"""
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='workflows', null=True, blank=True)
    is_template = models.BooleanField(default=False)
    created_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='created_workflows')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    def __str__(self):
        return self.name


class WorkflowStep(models.Model):
    """Individual steps in a workflow"""
    workflow = models.ForeignKey(Workflow, on_delete=models.CASCADE, related_name='steps')
    step_number = models.IntegerField()
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    is_required = models.BooleanField(default=True)
    estimated_time_minutes = models.IntegerField(null=True, blank=True)
    
    class Meta:
        ordering = ['step_number']
        unique_together = ['workflow', 'step_number']
    
    def __str__(self):
        return f"{self.workflow.name} - Step {self.step_number}: {self.title}"


class WorkflowExecution(models.Model):
    """Track workflow executions"""
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('in_progress', 'In Progress'),
        ('completed', 'Completed'),
        ('failed', 'Failed'),
    ]
    
    workflow = models.ForeignKey(Workflow, on_delete=models.CASCADE, related_name='executions')
    executed_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='workflow_executions')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    started_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    context_data = models.JSONField(default=dict, blank=True)
    
    def __str__(self):
        return f"{self.workflow.name} - {self.executed_by.username}"


class Analytics(models.Model):
    """Store analytics data for projects"""
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='analytics')
    metric_name = models.CharField(max_length=100)
    metric_value = models.FloatField()
    metric_data = models.JSONField(default=dict, blank=True)
    calculated_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-calculated_at']
    
    def __str__(self):
        return f"{self.project.name} - {self.metric_name}"


class UserProfile(models.Model):
    """User profile with role information"""
    ROLE_CHOICES = [
        ('project_manager', 'Project Manager'),
        ('team_member', 'Team Member'),
        ('developer', 'Developer'),
        ('viewer', 'Viewer'),
        ('internee', 'Internee'),
        ('designer', 'Designer'),
    ]
    
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default='team_member')
    # Company association (required for project_manager role)
    company = models.ForeignKey('Company', on_delete=models.SET_NULL, null=True, blank=True, related_name='user_profiles')
    # Track which company user created this user
    created_by_company_user = models.ForeignKey('CompanyUser', on_delete=models.SET_NULL, null=True, blank=True, related_name='created_users', help_text='Company user who created this user')
    # Additional fields from payPerProject
    company_name = models.CharField(max_length=255, blank=True, null=True)
    phone_number = models.CharField(max_length=20, blank=True, null=True, help_text="Phone number with country code")
    bio = models.TextField(blank=True, null=True)
    avatar_url = models.URLField(max_length=500, blank=True, null=True)
    location = models.CharField(max_length=255, blank=True, null=True)
    timezone = models.CharField(max_length=50, blank=True, null=True)
    website = models.URLField(max_length=255, blank=True, null=True)
    linkedin = models.URLField(max_length=255, blank=True, null=True)
    github = models.URLField(max_length=255, blank=True, null=True)
    email_notifications_enabled = models.BooleanField(default=True, help_text="Enable email notifications")
    has_seen_frontline_tutorial = models.BooleanField(default=False, help_text="Whether the user has completed or skipped the Frontline Agent onboarding tutorial")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    def __str__(self):
        return f"{self.user.username} - {self.get_role_display()}"
    
    def is_project_manager(self):
        """Check if user is a project manager"""
        return self.role == 'project_manager'
    
    def is_recruitment_agent(self):
        """Check if user is a recruitment agent"""
        return self.role == 'recruitment_agent'
    
    def is_frontline_agent(self):
        """Check if user is a frontline agent"""
        return self.role == 'frontline_agent'

    def is_marketing_agent(self):
        """Check if user is a marketing agent"""
        return self.role == 'marketing_agent'
    
    def is_developer(self):
        """Check if user is a developer"""
        return self.role == 'developer'
    
    def clean(self):
        """Validate that project_manager role has company"""
        from django.core.exceptions import ValidationError
        # Make company optional - users can add it later through profile update
        # Commented out strict validation to allow signup without company
        # if self.role == 'project_manager' and not self.company:
        #     raise ValidationError({
        #         'company': 'Project Manager role requires a company association.'
        #     })
        pass
    
    def save(self, *args, **kwargs):
        """Override save - validation is optional"""
        # Skip validation for now to allow signup without company
        # Users can add company later through profile settings
        super().save(*args, **kwargs)


@receiver(post_save, sender=User)
def create_user_profile(sender, instance, created, **kwargs):
    """Create a user profile when a new user is created"""
    if created:
        UserProfile.objects.get_or_create(user=instance)


@receiver(post_save, sender=User)
def save_user_profile(sender, instance, **kwargs):
    """Save user profile when user is saved"""
    try:
        # Try to get the profile without triggering a query if it doesn't exist
        profile = UserProfile.objects.get(user=instance)
        profile.save()
    except UserProfile.DoesNotExist:
        # Profile doesn't exist yet, create it
        UserProfile.objects.get_or_create(user=instance)
    except Exception:
        # If there's any other error (like table doesn't exist), just pass
        # This can happen during initial migrations
        pass


# ============================================================================
# payPerProject Additional Models - Project Management
# ============================================================================

class ProjectMilestone(models.Model):
    """Project milestone tracking"""
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('in_progress', 'In Progress'),
        ('completed', 'Completed'),
        ('cancelled', 'Cancelled'),
    ]
    
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='milestones')
    title = models.CharField(max_length=255)
    description = models.TextField(blank=True, null=True)
    due_date = models.DateField()
    status = models.CharField(max_length=50, choices=STATUS_CHOICES, default='pending')
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['due_date', 'created_at']
    
    def __str__(self):
        return f"{self.title} - {self.project.name}"


class ProjectDocument(models.Model):
    """Document storage for projects"""
    DOCUMENT_TYPE_CHOICES = [
        ('requirement', 'Requirement'),
        ('deliverable', 'Deliverable'),
        ('contract', 'Contract'),
        ('other', 'Other'),
    ]
    
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='documents')
    uploaded_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='uploaded_documents')
    file_name = models.CharField(max_length=255)
    file_path = models.CharField(max_length=500)
    file_type = models.CharField(max_length=50)
    file_size = models.BigIntegerField()
    document_type = models.CharField(max_length=50, choices=DOCUMENT_TYPE_CHOICES)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.file_name} - {self.project.name}"


class ProjectApplication(models.Model):
    """Freelancer applications for projects"""
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('shortlisted', 'Shortlisted'),
        ('accepted', 'Accepted'),
        ('rejected', 'Rejected'),
    ]
    
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='applications')
    freelancer = models.ForeignKey(User, on_delete=models.CASCADE, related_name='project_applications')
    proposal = models.TextField()
    estimated_cost = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    estimated_duration = models.IntegerField(null=True, blank=True, help_text="Duration in days")
    status = models.CharField(max_length=50, choices=STATUS_CHOICES, default='pending')
    applied_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-applied_at']
        unique_together = ['project', 'freelancer']
    
    def __str__(self):
        return f"{self.freelancer.username} - {self.project.name}"


class IndustryChallenge(models.Model):
    """Industry-specific challenges and solutions"""
    industry_slug = models.CharField(max_length=255)  # References Industry.slug
    challenge_title = models.CharField(max_length=255)
    challenge_description = models.TextField()
    solution = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['created_at']
    
    def __str__(self):
        return f"{self.challenge_title}"


# ============================================================================
# payPerProject Additional Models - Company Management
# ============================================================================

class Company(models.Model):
    """Company/organization information"""
    name = models.CharField(max_length=255)
    email = models.EmailField()
    phone = models.CharField(max_length=20, blank=True, null=True)
    address = models.CharField(max_length=500, blank=True, null=True)
    website = models.URLField(max_length=255, blank=True, null=True)
    industry = models.CharField(max_length=100, blank=True, null=True)
    company_size = models.CharField(max_length=50, blank=True, null=True)
    description = models.TextField(blank=True, null=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # Public key for embedding chat widget / web form on company's site (no login required)
    frontline_widget_key = models.CharField(max_length=64, unique=True, null=True, blank=True, db_index=True)
    # Comma-separated list of origins allowed to use the widget key (e.g. "https://acme.com,https://www.acme.com").
    # When blank, all origins are accepted (back-compat). Populated origins enforce origin/referer check.
    frontline_allowed_origins = models.TextField(blank=True, default='')
    # Customer-configurable widget appearance + behaviour. Defaults are injected in
    # the GET /frontline/widget/public-config/ endpoint so a blank row still renders a usable widget.
    # Shape: {
    #   "theme": {"primary_color": "#7c3aed", "launcher_text": "Chat with us", "position": "bottom-right", "logo_url": null},
    #   "pre_chat_form": {"enabled": true, "fields": ["name", "email"]},
    #   "operating_hours": {"enabled": false, "timezone_name": "UTC",
    #                        "schedule": {"mon": [["09:00","17:00"]], "tue": [...], ...},
    #                        "offline_message": "We're offline. Leave a message and we'll reply."},
    #   "require_captcha": false
    # }
    frontline_widget_config = models.JSONField(default=dict, blank=True,
                                               help_text='Widget theming + pre-chat form + operating hours + captcha toggle.')

    # Notification channel webhooks for the Frontline agent (N1).
    # Slack and Teams both use simple "incoming webhook" URLs — paste the URL
    # the chat platform issues, no OAuth dance needed. Empty string = channel
    # disabled. When a NotificationTemplate has channel='slack' or 'teams',
    # the send path POSTs the rendered body to the matching URL here.
    frontline_slack_webhook_url = models.URLField(blank=True, default='', max_length=500,
                                                  help_text='Slack incoming-webhook URL for Frontline notifications.')
    frontline_teams_webhook_url = models.URLField(blank=True, default='', max_length=500,
                                                  help_text='MS Teams incoming-webhook URL for Frontline notifications.')

    # Separate channel URLs for HR so HR alerts (probation, anniversaries,
    # review-due) can route to a different Slack channel than support alerts.
    # Empty = the channel is disabled for HR; a template setting channel='slack'
    # or 'teams' will fail-quiet with a log line.
    hr_slack_webhook_url = models.URLField(blank=True, default='', max_length=500,
                                           help_text='Slack incoming-webhook URL for HR notifications.')
    hr_teams_webhook_url = models.URLField(blank=True, default='', max_length=500,
                                           help_text='MS Teams incoming-webhook URL for HR notifications.')

    # Inbound email routing.
    # `support_inbox_slug` is the token used to route mail — e.g. slug 'acme' means
    # support+acme@<INBOUND_EMAIL_DOMAIN> lands on this tenant. Must be unique and URL-safe.
    # `support_from_email` is the address outbound ticket replies appear to come from.
    # `inbound_email_config` holds per-tenant overrides (custom reply-to, signature block, etc.).
    support_inbox_slug = models.CharField(max_length=64, unique=True, null=True, blank=True, db_index=True,
                                          help_text='Unique slug for inbound email routing (e.g. "acme" → support+acme@<domain>).')
    support_from_email = models.EmailField(blank=True, default='',
                                           help_text='Outbound "From" address for ticket replies. Falls back to DEFAULT_FROM_EMAIL.')
    inbound_email_config = models.JSONField(default=dict, blank=True,
                                            help_text='Per-tenant inbound/outbound email config: {"reply_to": "...", "signature_html": "..."}.')

    # Projects, tasks and meetings asked for in the PM chat are made at once, without the review card. Changes
    # and deletions are still reviewed. Set by an owner or admin on the Company profile page.
    pm_auto_confirm = models.BooleanField(
        default=False, help_text='Make projects, tasks and meetings asked for in the PM chat without asking to confirm.')

    # HubSpot CRM integration (Phase 3 §3.3).
    # Shape: {"enabled": true, "access_token": "<private-app-token>", "portal_id": "<optional>", "last_error": ""}
    # Access token is stored in the clear — tenant-owned Private App token that the tenant can revoke
    # any time from HubSpot settings; acceptable for MVP. Encryption-at-rest (KMS) is a follow-up.
    hubspot_config = models.JSONField(default=dict, blank=True,
                                      help_text='HubSpot private-app config: {enabled, access_token, portal_id, last_error}.')

    # Per-company Google Calendar connection for interview scheduling.
    # Populated after the company completes the OAuth "Connect" flow. When
    # `connected` is False (or refresh_token missing), no calendar event/Meet
    # link is created for that company's interviews — there is no global env
    # fallback, so every company uses its own connected calendar.
    # Shape: {"connected": bool, "refresh_token": "...", "google_email": "...",
    #         "calendar_id": "primary", "last_error": ""}
    google_calendar_config = models.JSONField(default=dict, blank=True,
                                              help_text='Per-company Google Calendar OAuth config: {connected, refresh_token, google_email, calendar_id, last_error}.')

    # The clock the company keeps. Leave is recorded in days, and the shared
    # calendar needs to know when a day starts: it reads the employee's own
    # zone, and this one for everyone who has none. Blank until an admin sets
    # it; days are then read in UTC, as they were before this existed.
    timezone_name = models.CharField(max_length=64, blank=True, default='',
                                     help_text="IANA time zone the company works in, e.g. Asia/Karachi. Blank = not set (UTC).")

    stripe_customer_id = models.CharField(max_length=255, null=True, blank=True, db_index=True,
                                          help_text="Stripe Customer ID for this company")

    class Meta:
        verbose_name_plural = 'Companies'
        ordering = ['name']
    
    def __str__(self):
        return self.name


class CompanyUser(models.Model):
    """Users belonging to companies"""
    ROLE_CHOICES = [
        ('owner', 'Owner'),
        ('admin', 'Admin'),
        ('manager', 'Manager'),
        ('recruiter', 'Recruiter'),
        ('company_user', 'Company User'),
        ('project_manager', 'Project Manager'),
        ('recruitment_agent', 'Recruitment Agent'),
        ('frontline_agent', 'Frontline Agent'),
        ('marketing_agent', 'Marketing Agent'),
        ('operations_agent', 'Operations Agent'),
        ('reply_draft_agent', 'Reply Draft Agent'),
        ('hr_agent', 'HR Support Agent'),
    ]

    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='company_users')
    email = models.EmailField()
    password_hash = models.CharField(max_length=255)
    full_name = models.CharField(max_length=255)
    role = models.CharField(max_length=50, choices=ROLE_CHOICES, default='admin')
    is_active = models.BooleanField(default=True)
    last_login = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    # Password reset via emailed OTP. `reset_otp` holds a keyed fingerprint of the
    # six-digit code, not the code (api/views/company_auth.py), and
    # `reset_otp_attempts` counts tries against it: five and the code is void.
    reset_otp = models.CharField(max_length=128, null=True, blank=True)
    reset_otp_expires = models.DateTimeField(null=True, blank=True)
    reset_otp_attempts = models.PositiveSmallIntegerField(default=0)

    # The employee-login row (auth.User) this dashboard login acts as. Several
    # agents store auth.User FKs — ticket.created_by, task assignees — so a
    # dashboard login needs one. The link is explicit because matching on the
    # email address is ambiguous: `unique_together` below allows the same
    # address in two different companies, and resolving by email collapsed both
    # onto a single auth.User, so every query scoped by created_by/assigned_to
    # spanned both tenants (FL-SEC-3 in MDS/FRONTLINE_AGENT_AUDIT.md).
    login_user = models.ForeignKey(
        'auth.User', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='company_logins',
    )

    class Meta:
        unique_together = ['company', 'email']
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.full_name} - {self.company.name}"
    
    @property
    def is_authenticated(self):
        """Compatibility property for Django's authentication system"""
        return True
    
    @property
    def is_anonymous(self):
        """Compatibility property for Django's authentication system"""
        return False
    
    def is_project_manager(self):
        """Check if user is a project manager"""
        return self.role == 'project_manager'
    
    def is_recruitment_agent(self):
        """Check if user is a recruitment agent"""
        return self.role == 'recruitment_agent'
    
    def is_frontline_agent(self):
        """Check if user is a frontline agent"""
        return self.role == 'frontline_agent'
    
    def is_marketing_agent(self):
        """Check if user is a marketing agent"""
        return self.role == 'marketing_agent'


class CompanyModulePurchase(models.Model):
    """Track which modules a company has purchased.

    `module_name` holds an Agent.slug. It used to be validated against a
    hand-written MODULE_CHOICES list that had drifted out of sync with the agent
    catalogue — ai_sdr_agent and exec_meeting_agent were missing, so those two
    could never be purchased even though they were otherwise fully set up. It now
    resolves from the Agent table, so a new agent is purchasable on insert.
    """

    STATUS_CHOICES = [
        ('active', 'Active'),
        ('past_due', 'Past Due'),
        ('cancelled', 'Cancelled'),
        ('expired', 'Expired'),
        ('trial', 'Trial'),
    ]

    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='module_purchases')
    module_name = AgentSlugField(max_length=50, choices=get_purchasable_agent_choices)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='active')
    price_paid = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True, help_text="Price paid at time of purchase")
    purchased_by = models.ForeignKey(CompanyUser, on_delete=models.SET_NULL, null=True, blank=True, related_name='purchases_made')
    purchased_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True, help_text="Locally-owned expiry: legacy one-time purchases and admin-granted complimentary access. Stripe subscriptions use current_period_end instead.")
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_reason = models.CharField(max_length=50, blank=True, null=True, help_text="Reason for cancellation (e.g., 'admin_deactivated', 'user_cancelled')")
    history_kept = models.BooleanField(null=True, blank=True, help_text="When deactivated by admin: True = history preserved, False = history deleted, None = not applicable")
    # Stripe subscription fields
    stripe_subscription_id = models.CharField(max_length=255, null=True, blank=True, unique=True,
                                              help_text="Stripe Subscription ID")
    current_period_start = models.DateTimeField(null=True, blank=True,
                                                help_text="Current billing period start (from Stripe)")
    current_period_end = models.DateTimeField(null=True, blank=True,
                                              help_text="Current billing period end (from Stripe). Source of truth for Stripe subscriptions.")
    cancel_at_period_end = models.BooleanField(default=False,
                                               help_text="True if user cancelled; subscription active until period end")
    is_complimentary = models.BooleanField(default=False,
                                           help_text="True if admin granted free access (bypasses Stripe lifecycle)")
    billing_interval = models.CharField(max_length=10, null=True, blank=True,
                                        choices=[('month', 'Monthly'), ('year', 'Yearly')],
                                        help_text="Billing interval for Stripe subscriptions")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        unique_together = ['company', 'module_name']
        ordering = ['-purchased_at']
        verbose_name = 'Company Module Purchase'
        verbose_name_plural = 'Company Module Purchases'
        indexes = [
            models.Index(fields=['company', 'module_name', 'status']),
            models.Index(fields=['status', 'expires_at']),
        ]
    
    def get_module_name_display(self):
        """Human label for the purchased module.

        Overrides Django's auto-generated version, which resolves only against
        the *current* `choices`. A retired or de-listed agent would otherwise
        render as a raw slug on historical purchases, so we look the name up in
        the Agent table irrespective of is_active/is_purchasable, and fall back
        to a humanised slug if the row is gone entirely.
        """
        agent = Agent.objects.filter(slug=self.module_name).only('name').first()
        if agent:
            return agent.name
        return (self.module_name or '').replace('_', ' ').title()

    def __str__(self):
        return f"{self.company.name} - {self.get_module_name_display()} ({self.status})"

    def is_active(self):
        """Check if purchase is currently active.

        Three sources of truth, checked in priority order:
          - complimentary (admin-granted): local `expires_at`. It takes priority
            over the Stripe branch because a row can keep a cancelled
            subscription id — see the note in toggle_company_agent_status — and
            that stale id must not drive access for a comped row.
          - Stripe subscription: Stripe's `current_period_end`.
          - legacy one-time purchase: local `expires_at`.

        Note `current_period_end` is only trusted when set. A NULL there means we
        failed to read the period off Stripe, and treating that as "no expiry"
        would grant permanent access; the calling code logs loudly when it happens.
        """
        if self.status != 'active':
            return False
        # Complimentary access — time-boxed by expires_at, never by Stripe.
        if self.is_complimentary:
            if self.expires_at and timezone.now() > self.expires_at:
                return False
            return True
        # Stripe subscription: use Stripe's billing period
        if self.stripe_subscription_id:
            if self.current_period_end and timezone.now() > self.current_period_end:
                return False
            return True
        # Legacy one-time purchase: use local expires_at
        if self.expires_at and timezone.now() > self.expires_at:
            return False
        return True

    @property
    def is_scheduled_for_cancellation(self):
        """True if the user cancelled but the subscription is still active until period end."""
        return bool(self.stripe_subscription_id and self.cancel_at_period_end and self.status == 'active')

    @property
    def subscription_status_label(self):
        """Human-friendly status that distinguishes Stripe vs complimentary vs legacy."""
        if self.is_complimentary:
            return 'complimentary'
        if self.is_scheduled_for_cancellation:
            return 'active_until_period_end'
        if self.stripe_subscription_id:
            return self.status
        return self.status


class CompanyRegistrationToken(models.Model):
    """Registration tokens for company user invitations"""
    token = models.CharField(max_length=255, unique=True)
    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='registration_tokens', null=True, blank=True)
    expires_at = models.DateTimeField()
    is_used = models.BooleanField(default=False)
    created_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='created_registration_tokens', null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    used_at = models.DateTimeField(null=True, blank=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"Token for {self.company.name if self.company else 'New Company'}"


class CompanyUserToken(models.Model):
    """A dashboard login's session: one per sign-in, so each device signs out on its own (CO-270).
    Not used for SESSION_IDLE_DAYS, it stops working (core/sign_in.py)."""
    company_user = models.ForeignKey(CompanyUser, on_delete=models.CASCADE, related_name='auth_tokens')
    key = models.CharField(max_length=40, unique=True, db_index=True)
    created = models.DateTimeField(auto_now_add=True)
    last_used = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Company User Token'
        verbose_name_plural = 'Company User Tokens'
    
    def save(self, *args, **kwargs):
        if not self.key:
            import secrets
            self.key = secrets.token_urlsafe(40)[:40]
        return super().save(*args, **kwargs)
    
    def __str__(self):
        return f"Token for {self.company_user.email}"


class UserToken(models.Model):
    """An employee or platform login's session (auth.User): one per sign-in (CO-270).

    DRF's own authtoken.Token allows one per login, shared by every device and good for ever. Those
    still work once: api.authentication.EmployeeTokenAuthentication turns one into a UserToken with
    the same key the first time it is used."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='session_tokens')
    key = models.CharField(max_length=40, unique=True, db_index=True)
    created = models.DateTimeField(auto_now_add=True)
    last_used = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'User session token'

    def __str__(self):
        return f"Session for {self.user.email or self.user.username}"


# ============================================================================
# payPerProject Additional Models - Financial
# ============================================================================

class PricingPlan(models.Model):
    """Subscription pricing plans"""
    name = models.CharField(max_length=50, unique=True)
    price = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3, default='GBP')
    description = models.TextField()
    features = models.TextField()
    is_featured = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        ordering = ['price']
    
    def __str__(self):
        return self.name


class Subscription(models.Model):
    """User subscriptions to pricing plans"""
    STATUS_CHOICES = [
        ('active', 'Active'),
        ('cancelled', 'Cancelled'),
        ('expired', 'Expired'),
        ('trial', 'Trial'),
    ]
    
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='subscriptions')
    plan = models.ForeignKey(PricingPlan, on_delete=models.CASCADE, related_name='subscriptions')
    status = models.CharField(max_length=50, choices=STATUS_CHOICES)
    started_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    auto_renew = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.user.username} - {self.plan.name}"


class Invoice(models.Model):
    """Billing invoices"""
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('paid', 'Paid'),
        ('overdue', 'Overdue'),
        ('cancelled', 'Cancelled'),
    ]
    
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='invoices')
    subscription = models.ForeignKey(Subscription, on_delete=models.SET_NULL, null=True, blank=True, related_name='invoices')
    invoice_number = models.CharField(max_length=50, unique=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3, default='GBP')
    status = models.CharField(max_length=50, choices=STATUS_CHOICES, default='pending')
    due_date = models.DateField()
    paid_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.invoice_number} - {self.user.username}"


class PaymentMethod(models.Model):
    """Stored payment methods"""
    TYPE_CHOICES = [
        ('credit_card', 'Credit Card'),
        ('debit_card', 'Debit Card'),
        ('bank_transfer', 'Bank Transfer'),
        ('paypal', 'PayPal'),
        ('other', 'Other'),
    ]
    
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='payment_methods')
    type = models.CharField(max_length=50, choices=TYPE_CHOICES)
    gateway_customer_id = models.CharField(max_length=255, blank=True, null=True)
    gateway_payment_method_id = models.CharField(max_length=255, blank=True, null=True)
    last_four = models.CharField(max_length=4, blank=True, null=True)
    brand = models.CharField(max_length=50, blank=True, null=True)
    expiry_month = models.PositiveSmallIntegerField(null=True, blank=True)
    expiry_year = models.PositiveSmallIntegerField(null=True, blank=True)
    is_default = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        ordering = ['-is_default', '-created_at']
    
    def __str__(self):
        return f"{self.user.username} - {self.get_type_display()}"


class Payment(models.Model):
    """Payment transactions"""
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('completed', 'Completed'),
        ('failed', 'Failed'),
        ('refunded', 'Refunded'),
    ]
    
    invoice = models.ForeignKey(Invoice, on_delete=models.SET_NULL, null=True, blank=True, related_name='payments')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='payments')
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3, default='GBP')
    payment_method = models.ForeignKey(PaymentMethod, on_delete=models.SET_NULL, null=True, blank=True, related_name='payments')
    payment_gateway = models.CharField(max_length=50)
    transaction_id = models.CharField(max_length=255, unique=True, null=True, blank=True)
    status = models.CharField(max_length=50, choices=STATUS_CHOICES, default='pending')
    processed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.transaction_id or 'No ID'} - {self.user.username}"


class Credit(models.Model):
    """User credit balance"""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='credit')
    balance = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    updated_at = models.DateTimeField(auto_now=True)
    
    def __str__(self):
        return f"{self.user.username} - {self.balance}"


class CreditTransaction(models.Model):
    """Credit transaction history"""
    TYPE_CHOICES = [
        ('earned', 'Earned'),
        ('spent', 'Spent'),
        ('refunded', 'Refunded'),
        ('expired', 'Expired'),
    ]
    
    credit = models.ForeignKey(Credit, on_delete=models.CASCADE, related_name='transactions')
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    type = models.CharField(max_length=50, choices=TYPE_CHOICES)
    description = models.TextField(blank=True, null=True)
    reference_type = models.CharField(max_length=50, blank=True, null=True)
    reference_id = models.BigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.credit.user.username} - {self.type} - {self.amount}"


class ReferralCode(models.Model):
    """Referral code system"""
    REWARD_TYPE_CHOICES = [
        ('credit', 'Credit'),
        ('discount', 'Discount'),
        ('cash', 'Cash'),
    ]
    
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='referral_codes')
    code = models.CharField(max_length=50, unique=True)
    reward_type = models.CharField(max_length=50, choices=REWARD_TYPE_CHOICES)
    reward_amount = models.DecimalField(max_digits=10, decimal_places=2)
    max_uses = models.IntegerField(null=True, blank=True)
    current_uses = models.IntegerField(default=0)
    expires_at = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.code} - {self.user.username}"


class Referral(models.Model):
    """Referral usage tracking"""
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('completed', 'Completed'),
        ('cancelled', 'Cancelled'),
    ]
    
    referral_code = models.ForeignKey(ReferralCode, on_delete=models.CASCADE, related_name='referrals')
    referrer = models.ForeignKey(User, on_delete=models.CASCADE, related_name='referrals_given')
    referred_user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='referrals_received')
    status = models.CharField(max_length=50, choices=STATUS_CHOICES, default='pending')
    reward_earned = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    reward_paid_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.referrer.username} -> {self.referred_user.username}"


# ============================================================================
# payPerProject Additional Models - Content Management
# ============================================================================

class BlogTag(models.Model):
    """Blog post tags"""
    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(max_length=100, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['name']
    
    def __str__(self):
        return self.name


class BlogPost(models.Model):
    """Blog/article posts"""
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('published', 'Published'),
        ('archived', 'Archived'),
    ]
    
    slug = models.SlugField(max_length=255, unique=True)
    title = models.CharField(max_length=255)
    description = models.TextField()
    content = models.TextField()
    author = models.ForeignKey(User, on_delete=models.CASCADE, related_name='blog_posts')
    category = models.CharField(max_length=100)
    featured_image = models.URLField(max_length=500, blank=True, null=True)
    status = models.CharField(max_length=50, choices=STATUS_CHOICES, default='draft')
    published_at = models.DateTimeField(null=True, blank=True)
    views_count = models.IntegerField(default=0)
    tags = models.ManyToManyField(BlogTag, through='BlogPostTag', related_name='posts')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        ordering = ['-published_at', '-created_at']
    
    def __str__(self):
        return self.title


class BlogPostTag(models.Model):
    """Junction table for blog posts and tags"""
    post = models.ForeignKey(BlogPost, on_delete=models.CASCADE, related_name='post_tags')
    tag = models.ForeignKey(BlogTag, on_delete=models.CASCADE, related_name='tag_posts')
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        unique_together = ['post', 'tag']
    
    def __str__(self):
        return f"{self.post.title} - {self.tag.name}"


class FAQ(models.Model):
    """Frequently asked questions"""
    question = models.TextField()
    answer = models.TextField()
    category = models.CharField(max_length=100, blank=True, null=True)
    display_order = models.IntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        ordering = ['display_order', 'created_at']
        verbose_name = 'FAQ'
        verbose_name_plural = 'FAQs'
    
    def __str__(self):
        return self.question[:100]


class Review(models.Model):
    """Customer reviews/testimonials"""
    client_name = models.CharField(max_length=255)
    company = models.CharField(max_length=255)
    quote = models.TextField()
    rating = models.DecimalField(max_digits=2, decimal_places=1)  # 1.0 to 5.0
    project = models.ForeignKey(Project, on_delete=models.SET_NULL, null=True, blank=True, related_name='reviews')
    featured = models.BooleanField(default=False)
    date = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-date', '-created_at']
    
    def __str__(self):
        return f"{self.client_name} - {self.rating}"


# ============================================================================
# payPerProject Additional Models - Communication
# ============================================================================

class ContactMessage(models.Model):
    """Contact form submissions"""
    STATUS_CHOICES = [
        ('new', 'New'),
        ('read', 'Read'),
        ('replied', 'Replied'),
        ('archived', 'Archived'),
    ]
    
    full_name = models.CharField(max_length=255)
    email = models.EmailField()
    phone = models.CharField(max_length=20, blank=True, null=True)
    project_title = models.CharField(max_length=255, blank=True, null=True)
    message = models.TextField()
    attachment_path = models.CharField(max_length=500, blank=True, null=True)
    status = models.CharField(max_length=50, choices=STATUS_CHOICES, default='new')
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.full_name} - {self.email}"


class Complaint(models.Model):
    """Customer complaints"""
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('in_review', 'In Review'),
        ('resolved', 'Resolved'),
        ('archived', 'Archived'),
    ]
    
    complaint_name = models.CharField(max_length=255, blank=True, null=True)
    complaint_email = models.EmailField()
    complaint_message = models.TextField()
    status = models.CharField(max_length=50, choices=STATUS_CHOICES, default='pending')
    resolved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.complaint_email} - {self.status}"


class Consultation(models.Model):
    """Consultation requests"""
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('scheduled', 'Scheduled'),
        ('completed', 'Completed'),
        ('cancelled', 'Cancelled'),
    ]
    
    client = models.ForeignKey(User, on_delete=models.CASCADE, related_name='consultations')
    project_type = models.CharField(max_length=100)
    requirements = models.TextField()
    budget_range = models.CharField(max_length=100, blank=True, null=True)
    timeline = models.CharField(max_length=100, blank=True, null=True)
    status = models.CharField(max_length=50, choices=STATUS_CHOICES, default='pending')
    scheduled_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.client.username} - {self.project_type}"


class ChatbotConversation(models.Model):
    """Chatbot conversation sessions"""
    STATUS_CHOICES = [
        ('active', 'Active'),
        ('closed', 'Closed'),
        ('archived', 'Archived'),
    ]
    
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='chatbot_conversations')
    session_id = models.CharField(max_length=255, unique=True)
    status = models.CharField(max_length=50, choices=STATUS_CHOICES, default='active')
    started_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"Session {self.session_id} - {self.status}"


class ChatbotMessage(models.Model):
    """Chatbot conversation messages"""
    SENDER_TYPE_CHOICES = [
        ('user', 'User'),
        ('bot', 'Bot'),
    ]
    
    conversation = models.ForeignKey(ChatbotConversation, on_delete=models.CASCADE, related_name='messages')
    sender_type = models.CharField(max_length=50, choices=SENDER_TYPE_CHOICES)
    message = models.TextField()
    metadata = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['created_at']
    
    def __str__(self):
        return f"{self.sender_type} - {self.message[:50]}"


# ============================================================================
# payPerProject Additional Models - User Management
# ============================================================================

class UserSession(models.Model):
    """User session management"""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='user_sessions')
    session_token = models.CharField(max_length=255, unique=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(blank=True, null=True)
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.user.username} - {self.session_token[:20]}..."


class UserVerification(models.Model):
    """Email/phone verification tokens"""
    TYPE_CHOICES = [
        ('email', 'Email'),
        ('phone', 'Phone'),
        ('password_reset', 'Password Reset'),
    ]
    
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='verifications')
    token = models.CharField(max_length=255, unique=True)
    type = models.CharField(max_length=50, choices=TYPE_CHOICES)
    verified = models.BooleanField(default=False)
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.user.username} - {self.type}"


class UserActivityLog(models.Model):
    """Activity tracking for users"""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='activity_logs')
    action = models.CharField(max_length=100)
    entity_type = models.CharField(max_length=50, blank=True, null=True)
    entity_id = models.BigIntegerField(null=True, blank=True)
    details = models.TextField(blank=True, null=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.user.username} - {self.action}"


# ============================================================================
# payPerProject Additional Models - Analytics & Tracking
# ============================================================================

class AnalyticsEvent(models.Model):
    """Analytics event tracking"""
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='analytics_events')
    event_type = models.CharField(max_length=100)
    event_name = models.CharField(max_length=255)
    properties = models.TextField(blank=True, null=True)  # JSON stored as text
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.event_name} - {self.event_type}"


class PageView(models.Model):
    """Page view tracking"""
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='page_views')
    page_path = models.CharField(max_length=500)
    referrer = models.CharField(max_length=500, blank=True, null=True)
    session_id = models.CharField(max_length=255, blank=True, null=True)
    duration = models.IntegerField(null=True, blank=True, help_text="Duration in seconds")
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.page_path} - {self.user.username if self.user else 'Anonymous'}"


class Notification(models.Model):
    """User notifications"""
    NOTIFICATION_TYPE_CHOICES = [
        ('task_assigned', 'Task Assigned'),
        ('task_updated', 'Task Updated'),
        ('task_completed', 'Task Completed'),
        ('comment_added', 'Comment Added'),
        ('project_updated', 'Project Updated'),
        ('team_member_added', 'Team Member Added'),
        ('deadline_approaching', 'Deadline Approaching'),
        ('milestone_reached', 'Milestone Reached'),
        ('mention', 'Mention'),
        ('meeting_request', 'Meeting Request'),
        ('quota_warning', 'Token Quota Warning'),
        ('quota_exhausted', 'Token Quota Exhausted'),
    ]
    
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notifications')
    type = models.CharField(max_length=50)  # Keep for backward compatibility
    notification_type = models.CharField(max_length=50, choices=NOTIFICATION_TYPE_CHOICES, blank=True, null=True)
    title = models.CharField(max_length=255)
    message = models.TextField()
    link = models.CharField(max_length=500, blank=True, null=True)
    action_url = models.CharField(max_length=500, blank=True, null=True, help_text="URL for action button")
    is_read = models.BooleanField(default=False)
    read_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.user.username} - {self.title}"


# ============================================================================
# payPerProject Additional Models - System
# ============================================================================

class AIPredictorSubmission(models.Model):
    """AI project predictor submissions"""
    email = models.EmailField()
    project_type = models.CharField(max_length=100)
    project_data = models.TextField()  # JSON stored as text
    predicted_cost = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    predicted_duration = models.IntegerField(null=True, blank=True, help_text="Duration in days")
    predicted_team_size = models.IntegerField(null=True, blank=True)
    prediction_confidence = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.email} - {self.project_type}"


class QuizResponse(models.Model):
    """Quiz/questionnaire responses"""
    email = models.EmailField()
    name = models.CharField(max_length=255, blank=True, null=True)
    location = models.CharField(max_length=255, blank=True, null=True)
    industry = models.CharField(max_length=100, blank=True, null=True)
    goal = models.CharField(max_length=100, blank=True, null=True)
    project_type = models.CharField(max_length=100, blank=True, null=True)
    responses = models.TextField()  # JSON stored as text
    recommendations = models.TextField(blank=True, null=True)  # JSON stored as text
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.email} - {self.project_type or 'Unknown'}"


class TalentRequest(models.Model):
    """Talent/recruitment requests"""
    EXPERIENCE_LEVEL_CHOICES = [
        ('junior', 'Junior'),
        ('mid', 'Mid'),
        ('senior', 'Senior'),
        ('expert', 'Expert'),
    ]
    
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('in_progress', 'In Progress'),
        ('fulfilled', 'Fulfilled'),
        ('cancelled', 'Cancelled'),
    ]
    
    client = models.ForeignKey(User, on_delete=models.CASCADE, related_name='talent_requests')
    title = models.CharField(max_length=255)
    description = models.TextField()
    skills_required = models.TextField(blank=True, null=True)
    experience_level = models.CharField(max_length=50, choices=EXPERIENCE_LEVEL_CHOICES, blank=True, null=True)
    status = models.CharField(max_length=50, choices=STATUS_CHOICES, default='pending')
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.title} - {self.client.username}"


class WhiteLabelProduct(models.Model):
    """White-label product catalog"""
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('active', 'Active'),
        ('inactive', 'Inactive'),
    ]
    
    name = models.CharField(max_length=255)
    description = models.TextField()
    category = models.CharField(max_length=100)
    partner = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='white_label_products')
    featured = models.BooleanField(default=False)
    status = models.CharField(max_length=50, choices=STATUS_CHOICES, default='draft')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return self.name


# ============================================================================
# Project Manager Agent Feature Models - Phase 1
# ============================================================================

# Email & Communication Features
class EmailTemplate(models.Model):
    """Email templates for notifications"""
    name = models.CharField(max_length=100)
    template_type = models.CharField(max_length=50, help_text="e.g., task_assigned, task_reminder, milestone_reminder")
    subject_template = models.CharField(max_length=255)
    body_html_template = models.TextField(blank=True, null=True)
    body_text_template = models.TextField(blank=True, null=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        ordering = ['name']
        unique_together = ['name', 'template_type']
    
    def __str__(self):
        return f"{self.name} ({self.template_type})"


class EmailLog(models.Model):
    """Log of sent emails"""
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('sent', 'Sent'),
        ('failed', 'Failed'),
    ]
    
    recipient = models.EmailField()
    subject = models.CharField(max_length=255)
    template = models.ForeignKey(EmailTemplate, on_delete=models.SET_NULL, null=True, blank=True)
    sent_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    error_message = models.TextField(blank=True, null=True)
    related_object_type = models.CharField(max_length=50, blank=True, null=True, help_text="e.g., Task, Project, Meeting")
    related_object_id = models.IntegerField(null=True, blank=True)
    
    class Meta:
        ordering = ['-sent_at']
        indexes = [
            models.Index(fields=['recipient', '-sent_at']),
            models.Index(fields=['status', '-sent_at']),
        ]
    
    def __str__(self):
        return f"{self.recipient} - {self.subject} - {self.status}"


class EmailReminder(models.Model):
    """Scheduled email reminders"""
    REMINDER_TYPE_CHOICES = [
        ('task_due', 'Task Due Date'),
        ('task_assigned', 'Task Assigned'),
        ('milestone_due', 'Milestone Due Date'),
        ('meeting_upcoming', 'Meeting Upcoming'),
        ('task_overdue', 'Task Overdue'),
    ]
    
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('sent', 'Sent'),
        ('cancelled', 'Cancelled'),
        ('failed', 'Failed'),
    ]
    
    reminder_type = models.CharField(max_length=50, choices=REMINDER_TYPE_CHOICES)
    task = models.ForeignKey('Task', on_delete=models.CASCADE, null=True, blank=True, related_name='email_reminders')
    milestone = models.ForeignKey('ProjectMilestone', on_delete=models.CASCADE, null=True, blank=True, related_name='email_reminders')
    meeting = models.ForeignKey('Meeting', on_delete=models.CASCADE, null=True, blank=True, related_name='email_reminders')
    recipient = models.ForeignKey(User, on_delete=models.CASCADE, related_name='email_reminders')
    reminder_time = models.DateTimeField(help_text="When to send the reminder")
    sent_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['reminder_time']
        indexes = [
            models.Index(fields=['status', 'reminder_time']),
            models.Index(fields=['reminder_type', 'status']),
        ]
    
    def __str__(self):
        return f"{self.reminder_type} - {self.recipient.username} - {self.reminder_time}"


# Notification System Enhancements
class NotificationPreference(models.Model):
    """User notification preferences"""
    NOTIFICATION_TYPE_CHOICES = [
        ('task_assigned', 'Task Assigned'),
        ('task_updated', 'Task Updated'),
        ('task_completed', 'Task Completed'),
        ('comment_added', 'Comment Added'),
        ('project_updated', 'Project Updated'),
        ('team_member_added', 'Team Member Added'),
        ('deadline_approaching', 'Deadline Approaching'),
        ('daily_digest', 'Daily Digest'),
        ('weekly_digest', 'Weekly Digest'),
    ]
    
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notification_preferences')
    notification_type = models.CharField(max_length=50, choices=NOTIFICATION_TYPE_CHOICES)
    email_enabled = models.BooleanField(default=True)
    in_app_enabled = models.BooleanField(default=True)
    frequency = models.CharField(max_length=20, default='immediate', help_text="immediate, daily, weekly")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        unique_together = ['user', 'notification_type']
        ordering = ['user', 'notification_type']
    
    def __str__(self):
        return f"{self.user.username} - {self.notification_type}"


class NotificationSetting(models.Model):
    """A dashboard login's choice for one topic of notification: in the bell,
    by email, or both. The topics and their defaults are in
    `core.notification_settings`; no row means the default. A row with topic
    'all' and email off pauses every email."""
    company_user = models.ForeignKey('CompanyUser', on_delete=models.CASCADE, related_name='notification_settings')
    topic = models.CharField(max_length=40)
    in_app = models.BooleanField(default=True)
    email = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [('company_user', 'topic')]

    def __str__(self):
        return f"{self.company_user_id} · {self.topic}: bell={self.in_app} email={self.email}"


class DoNotEmail(models.Model):
    """An address this company must not send outreach to: it unsubscribed,
    bounced, or was added by hand. One list for every agent that does outreach,
    read and written through `core.do_not_email`. `email` is lower-cased."""
    REASON_CHOICES = [('unsubscribed', 'Unsubscribed'), ('bounced', 'Bounced'), ('manual', 'Added by hand')]

    company = models.ForeignKey('Company', on_delete=models.CASCADE, related_name='do_not_email')
    email = models.CharField(max_length=254)
    reason = models.CharField(max_length=20, choices=REASON_CHOICES, default='unsubscribed')
    source = models.CharField(max_length=30, blank=True, default='')
    note = models.CharField(max_length=255, blank=True, default='')
    added_by = models.ForeignKey('CompanyUser', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [('company', 'email')]
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"{self.company_id} · {self.email} ({self.reason})"


class QuickChat(models.Model):
    """One conversation in an agent's floating Quick Chat (PM, HR, Frontline),
    kept on the server so it follows its login to any browser or device. It
    used to live in the browser alone: lost on another computer or after
    clearing it, and shown to whoever logged in next on a shared one.

    `client_id` is the id the browser gave it; the browser saves the whole
    conversation each time, as it did locally."""
    AGENT_CHOICES = [('pm', 'Project Manager'), ('hr', 'HR'), ('frontline', 'Frontline'),
                     ('assistant', 'Company Assistant')]

    company_user = models.ForeignKey('CompanyUser', on_delete=models.CASCADE, related_name='quick_chats')
    agent = models.CharField(max_length=20, choices=AGENT_CHOICES)
    mode = models.CharField(max_length=20, blank=True, default='', help_text="PM: 'pilot' or 'qa'")
    client_id = models.CharField(max_length=64)
    title = models.CharField(max_length=255, default='Chat')
    messages = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [('company_user', 'agent', 'client_id')]
        indexes = [models.Index(fields=['company_user', 'agent', 'mode', '-updated_at'],
                                name='core_quickchat_list_idx')]

    def __str__(self):
        return f"{self.agent}/{self.mode or '-'} · {self.title[:40]}"


# Task Monitoring & Activity Tracking
class TaskTag(models.Model):
    """Tags for categorizing tasks"""
    name = models.CharField(max_length=50)
    color = models.CharField(max_length=7, default='#3B82F6', help_text="Hex color code")
    project = models.ForeignKey('Project', on_delete=models.CASCADE, null=True, blank=True, related_name='task_tags')
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['name']
        unique_together = ['name', 'project']
    
    def __str__(self):
        return self.name


class TaskActivityLog(models.Model):
    """Log of task activities and changes"""
    ACTION_TYPE_CHOICES = [
        ('created', 'Created'),
        ('updated', 'Updated'),
        ('status_changed', 'Status Changed'),
        ('assigned', 'Assigned'),
        ('unassigned', 'Unassigned'),
        ('due_date_changed', 'Due Date Changed'),
        ('priority_changed', 'Priority Changed'),
        ('comment_added', 'Comment Added'),
        ('attachment_added', 'Attachment Added'),
        ('completed', 'Completed'),
        ('reopened', 'Reopened'),
    ]
    
    task = models.ForeignKey('Task', on_delete=models.CASCADE, related_name='activity_logs')
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='task_activities')
    action_type = models.CharField(max_length=50, choices=ACTION_TYPE_CHOICES)
    old_value = models.TextField(blank=True, null=True)
    new_value = models.TextField(blank=True, null=True)
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['task', '-created_at']),
            models.Index(fields=['user', '-created_at']),
        ]
    
    def __str__(self):
        return f"{self.task.title} - {self.action_type} - {self.created_at}"


class DashboardView(models.Model):
    """Saved dashboard views and filters"""
    VIEW_TYPE_CHOICES = [
        ('list', 'List View'),
        ('kanban', 'Kanban Board'),
        ('calendar', 'Calendar View'),
        ('gantt', 'Gantt Chart'),
    ]
    
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='dashboard_views')
    name = models.CharField(max_length=100)
    view_type = models.CharField(max_length=20, choices=VIEW_TYPE_CHOICES, default='list')
    filters_json = models.JSONField(default=dict, blank=True, help_text="Stored filter criteria")
    columns_json = models.JSONField(default=dict, blank=True, help_text="Column configuration")
    is_default = models.BooleanField(default=False)
    is_shared = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        ordering = ['-is_default', 'name']
    
    def __str__(self):
        return f"{self.user.username} - {self.name}"


# Task Comments & Discussion
class TaskComment(models.Model):
    """Comments on tasks"""
    task = models.ForeignKey('Task', on_delete=models.CASCADE, related_name='comments')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='task_comments')
    comment_text = models.TextField()
    parent_comment = models.ForeignKey('self', on_delete=models.CASCADE, null=True, blank=True, related_name='replies')
    is_edited = models.BooleanField(default=False)
    edited_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        ordering = ['created_at']
        indexes = [
            models.Index(fields=['task', '-created_at']),
        ]
    
    def __str__(self):
        return f"Comment on {self.task.title} by {self.user.username}"


class CommentAttachment(models.Model):
    """File attachments for task comments"""
    comment = models.ForeignKey(TaskComment, on_delete=models.CASCADE, related_name='attachments')
    file_name = models.CharField(max_length=255)
    file_path = models.CharField(max_length=500)
    file_size = models.BigIntegerField(help_text="File size in bytes")
    file_type = models.CharField(max_length=50)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.file_name} - {self.comment.task.title}"


# Time Tracking
class TimeEntry(models.Model):
    """Time entries for tasks"""
    task = models.ForeignKey('Task', on_delete=models.CASCADE, related_name='time_entries')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='time_entries')
    date = models.DateField()
    hours = models.DecimalField(max_digits=6, decimal_places=2)
    description = models.TextField(blank=True, null=True)
    billable = models.BooleanField(default=True)
    approved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='approved_time_entries')
    approved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        ordering = ['-date', '-created_at']
        indexes = [
            models.Index(fields=['task', '-date']),
            models.Index(fields=['user', '-date']),
            models.Index(fields=['date', 'user']),
        ]
        verbose_name_plural = 'Time Entries'
    
    def __str__(self):
        return f"{self.user.username} - {self.task.title} - {self.hours}h - {self.date}"


class TimerSession(models.Model):
    """Active timer sessions"""
    task = models.ForeignKey('Task', on_delete=models.CASCADE, related_name='timer_sessions')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='timer_sessions')
    started_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    duration_minutes = models.IntegerField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    description = models.TextField(blank=True, null=True)
    
    class Meta:
        ordering = ['-started_at']
        indexes = [
            models.Index(fields=['user', 'is_active']),
        ]
    
    def __str__(self):
        status = "Active" if self.is_active else "Completed"
        return f"{self.user.username} - {self.task.title} - {status}"


# Project Health & Risk Management
class ProjectHealthScore(models.Model):
    """Project health scores over time"""
    project = models.ForeignKey('Project', on_delete=models.CASCADE, related_name='health_scores')
    date = models.DateField()
    overall_score = models.IntegerField(help_text="Score 0-100")
    budget_score = models.IntegerField(null=True, blank=True, help_text="Score 0-100")
    timeline_score = models.IntegerField(null=True, blank=True, help_text="Score 0-100")
    resource_score = models.IntegerField(null=True, blank=True, help_text="Score 0-100")
    quality_score = models.IntegerField(null=True, blank=True, help_text="Score 0-100")
    calculated_at = models.DateTimeField(auto_now_add=True)
    notes = models.TextField(blank=True, null=True)
    
    class Meta:
        ordering = ['-date', '-calculated_at']
        unique_together = ['project', 'date']
        indexes = [
            models.Index(fields=['project', '-date']),
        ]
    
    def __str__(self):
        return f"{self.project.name} - {self.date} - Score: {self.overall_score}"


class ProjectRisk(models.Model):
    """Project risks and mitigation plans"""
    SEVERITY_CHOICES = [
        ('low', 'Low'),
        ('medium', 'Medium'),
        ('high', 'High'),
        ('critical', 'Critical'),
    ]
    
    STATUS_CHOICES = [
        ('identified', 'Identified'),
        ('monitoring', 'Monitoring'),
        ('mitigating', 'Mitigating'),
        ('resolved', 'Resolved'),
        ('closed', 'Closed'),
    ]
    
    project = models.ForeignKey('Project', on_delete=models.CASCADE, related_name='risks')
    task = models.ForeignKey('Task', on_delete=models.SET_NULL, null=True, blank=True, related_name='related_risks')
    title = models.CharField(max_length=255)
    description = models.TextField()
    severity = models.CharField(max_length=20, choices=SEVERITY_CHOICES, default='medium')
    probability = models.IntegerField(default=50, help_text="Probability percentage 0-100")
    impact = models.CharField(max_length=255, blank=True, null=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='identified')
    mitigation_plan = models.TextField(blank=True, null=True)
    identified_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='identified_risks')
    identified_at = models.DateTimeField(auto_now_add=True)
    resolved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='resolved_risks')
    resolved_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        ordering = ['-severity', '-identified_at']
        indexes = [
            models.Index(fields=['project', 'status']),
            models.Index(fields=['severity', 'status']),
        ]
    
    def __str__(self):
        return f"{self.project.name} - {self.title} - {self.severity}"


class ProjectIssue(models.Model):
    """Project issues and blockers"""
    SEVERITY_CHOICES = [
        ('low', 'Low'),
        ('medium', 'Medium'),
        ('high', 'High'),
        ('critical', 'Critical'),
    ]
    
    STATUS_CHOICES = [
        ('open', 'Open'),
        ('in_progress', 'In Progress'),
        ('resolved', 'Resolved'),
        ('closed', 'Closed'),
    ]
    
    project = models.ForeignKey('Project', on_delete=models.CASCADE, related_name='issues')
    task = models.ForeignKey('Task', on_delete=models.SET_NULL, null=True, blank=True, related_name='issues')
    title = models.CharField(max_length=255)
    description = models.TextField()
    severity = models.CharField(max_length=20, choices=SEVERITY_CHOICES, default='medium')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='open')
    reported_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='reported_issues')
    resolved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='resolved_issues')
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolution_notes = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        ordering = ['-severity', '-created_at']
        indexes = [
            models.Index(fields=['project', 'status']),
            models.Index(fields=['status', '-created_at']),
        ]
    
    def __str__(self):
        return f"{self.project.name} - {self.title} - {self.status}"


# Task Attachments
class TaskAttachment(models.Model):
    """File attachments for tasks"""
    task = models.ForeignKey('Task', on_delete=models.CASCADE, related_name='attachments')
    file_name = models.CharField(max_length=255)
    file_path = models.CharField(max_length=500)
    file_size = models.BigIntegerField(help_text="File size in bytes")
    file_type = models.CharField(max_length=50)
    uploaded_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='task_attachments')
    download_count = models.IntegerField(default=0)
    description = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['task', '-created_at']),
        ]
    
    def __str__(self):
        return f"{self.file_name} - {self.task.title}"


# ============================================================================
# API Key Management + Per-Agent Token Quotas
# ============================================================================

class Agent(models.Model):
    """The catalogue of AI agents the platform sells — the single source of truth.

    Adding a new agent is a DB row, not a code change: every admin dropdown,
    filter and pricing screen reads this table via `GET /api/agents/`. Historically
    the list lived in hand-maintained `choices=` lists duplicated across the models,
    the API-key service and the frontend, which drifted (AI SDR and Exec Meeting
    were sellable as API keys but missing from MODULE_CHOICES, so they could never
    be purchased). Keep this table authoritative — don't re-introduce literal lists.

    `slug` is the stable machine key used everywhere (e.g. 'recruitment_agent') and
    is what other tables store; it must not change once rows reference it.
    """
    slug = models.SlugField(
        max_length=50, unique=True, db_index=True,
        help_text="Stable machine key, e.g. 'recruitment_agent'. Never change once in use.",
    )
    name = models.CharField(max_length=100, help_text='Display name shown in the UI.')
    description = models.TextField(
        blank=True, default='',
        help_text='Short marketing blurb shown on the pricing / module cards.',
    )
    features = models.JSONField(
        default=list, blank=True,
        help_text='List of feature bullet strings shown on the pricing card.',
    )
    default_provider = models.CharField(
        max_length=20, default='groq',
        help_text="LLM provider this agent uses by default (e.g. 'groq', 'openai').",
    )
    # Purchasable = appears in the module/purchase flow. An agent can exist and be
    # configurable (API keys, pricing) while not yet on sale.
    is_purchasable = models.BooleanField(
        default=True, help_text='Whether companies can buy this agent as a module.',
    )
    # is_active=False hides the agent from dropdowns//api/agents/ without deleting
    # it, so historical purchases and usage rows keep resolving their slug.
    is_active = models.BooleanField(
        default=True, db_index=True,
        help_text='Uncheck to retire an agent — hides it from lists without breaking existing rows.',
    )
    sort_order = models.PositiveIntegerField(
        default=0, help_text='Lower numbers appear first in lists.',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['sort_order', 'name']
        verbose_name = 'Agent'
        verbose_name_plural = 'Agents'

    def __str__(self):
        return self.name


# Human-readable display names for agent slugs — used by subscription, purchase,
# and notification code across the platform.
MODULE_DISPLAY_NAMES = {
    'recruitment_agent': 'Recruitment Agent',
    'marketing_agent': 'Marketing Agent',
    'project_manager_agent': 'Project Manager Agent',
    'frontline_agent': 'Frontline Agent',
    'operations_agent': 'Operations Agent',
    'reply_draft_agent': 'Reply Draft Agent',
    'hr_agent': 'HR Support Agent',
    'ai_sdr_agent': 'AI SDR Agent',
    'crm_sync_agent': 'CRM & System Sync Agent',
    'data_analyst_agent': 'AI Data Analyst',
    'exec_meeting_agent': 'AI Executive Meeting Assistant',
    'company_assistant': 'Company Assistant',
}


# Backwards-compatible name: reads live from the Agent table. Kept so the many
# existing `AGENT_CHOICES` consumers — `for slug, label in AGENT_CHOICES`,
# `dict(AGENT_CHOICES)`, `{s for s, _ in AGENT_CHOICES}` — keep working unchanged.
AGENT_CHOICES = get_agent_choices


class _AgentDefaultProvider:
    """Lazily DB-backed stand-in for the old `AGENT_DEFAULT_PROVIDER` dict.

    Callers only ever do `.get(agent_name, fallback)`, so that's what we support.
    """

    def get(self, agent_name, default='openai'):
        try:
            agent = Agent.objects.filter(slug=agent_name).only('default_provider').first()
            return agent.default_provider if agent and agent.default_provider else default
        except Exception:
            return default

    def __getitem__(self, agent_name):
        try:
            return Agent.objects.get(slug=agent_name).default_provider
        except Exception as exc:
            raise KeyError(agent_name) from exc

PROVIDER_CHOICES = [
    ('openai', 'OpenAI'),
    ('claude', 'Claude / Anthropic'),
    ('gemini', 'Google Gemini'),
    ('groq', 'Groq (Llama)'),
    ('grok', 'xAI Grok'),
]

# Free AI tokens per agent a company gets when it buys the agent (AdminPricingConfig's default and fallback).
# 10,000,000 from 25 Oct 2026, for now, so testing and demos don't run out (the client meeting did at
# 100,000); migration core 0119 set the pricing rows to it. Existing companies' balances were not changed.
DEFAULT_FREE_TOKENS = 10_000_000


class CompanyAPIKey(models.Model):
    """LLM provider key used by one company for one agent.

    Two modes:
      - `byok`: user supplied their own key, we don't meter or block them
        (we only show an info-only usage counter).
      - `managed`: admin assigned a platform-owned key to this company/agent
        combination; usage is metered against AgentTokenQuota and hard-blocked
        when the included quota is exhausted.

    Renewal fields (managed keys only):
      - renewal_period: how often the token quota resets (weekly always resets
        regardless of billing period — monthly/yearly just affect billing).
      - valid_until: when this key expires and company must renew (pay again).
      - tokens_per_period: tokens granted at each weekly reset cycle.
    """
    MODE_CHOICES = [
        ('byok', 'Bring Your Own Key'),
        ('managed', 'Managed by Admin'),
    ]
    STATUS_CHOICES = [
        ('active', 'Active'),
        ('revoked', 'Revoked'),
        ('expired', 'Expired'),
    ]
    RENEWAL_PERIOD_CHOICES = [
        ('none',    'One-time (no renewal)'),
        ('monthly', 'Monthly'),
        ('yearly',  'Yearly'),
    ]

    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='api_keys')
    agent_name = AgentSlugField(max_length=50, choices=get_agent_choices)
    provider = models.CharField(max_length=20, choices=PROVIDER_CHOICES, default='openai')
    mode = models.CharField(max_length=10, choices=MODE_CHOICES)
    encrypted_key = models.TextField(help_text='Fernet-encrypted provider key')
    key_prefix = models.CharField(max_length=8, blank=True, help_text='First 4 chars, shown in UI')
    key_suffix = models.CharField(max_length=8, blank=True, help_text='Last 4 chars, shown in UI')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='active')
    assigned_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='assigned_api_keys',
        help_text='Superadmin who assigned this managed key (null for BYOK)',
    )
    # Renewal / expiry fields — managed keys only
    renewal_period = models.CharField(
        max_length=10, choices=RENEWAL_PERIOD_CHOICES, default='none',
        help_text='Billing renewal cycle. Token quota resets weekly regardless.',
    )
    valid_until = models.DateTimeField(
        null=True, blank=True,
        help_text='Key expiry date. After this date the key is auto-expired and company must renew.',
    )
    tokens_per_period = models.BigIntegerField(
        default=0,
        help_text='Tokens to grant at each reset cycle. 0 = use managed_included_tokens as a one-time set.',
    )
    # How many days between automatic token resets (default 7 = weekly). Admin
    # can set 10 / 14 / 30 / custom per (company, agent) at assign time. Only
    # matters when renewal_period != 'none'.
    reset_interval_days = models.PositiveIntegerField(
        default=7,
        help_text='Days between automatic token resets (default 7). Used when renewal is active.',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ['company', 'agent_name', 'mode']
        indexes = [
            models.Index(fields=['company', 'agent_name', 'status']),
        ]
        verbose_name = 'Company API Key'
        verbose_name_plural = 'Company API Keys'

    def __str__(self):
        return f"{self.company.name} / {self.agent_name} / {self.mode}"

    def get_plaintext_key(self) -> str:
        from core.crypto_utils import decrypt_secret
        return decrypt_secret(self.encrypted_key)

    def set_plaintext_key(self, plaintext: str) -> None:
        from core.crypto_utils import encrypt_secret
        self.encrypted_key = encrypt_secret(plaintext)
        self.key_prefix = plaintext[:4] if plaintext else ''
        self.key_suffix = plaintext[-4:] if plaintext and len(plaintext) > 4 else ''

    @property
    def masked_display(self) -> str:
        if not self.key_prefix and not self.key_suffix:
            return ''
        return f"{self.key_prefix}{'*' * 8}{self.key_suffix}"


class AgentTokenQuota(models.Model):
    """Per-(company, agent) included-token balance for managed-key usage.

    A row is created when the company PURCHASES the agent (not on signup).
    Initial `included_tokens` is copied from `AdminPricingConfig.free_tokens_on_purchase`
    for that agent at purchase time (snapshot — later pricing changes don't
    retroactively affect this customer).

    BYOK usage is recorded in LLMUsage but does NOT decrement this counter —
    only managed-mode calls do. When used_tokens reaches included_tokens the
    agent is hard-blocked until the user either adds their own BYOK key or
    an admin approves a managed-key request.
    """
    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='agent_quotas')
    agent_name = AgentSlugField(max_length=50, choices=get_agent_choices)
    # DB was renamed out-of-band to platform_* / managed_* variants. Model field
    # names kept stable for code compatibility; db_column maps to the actual column.
    included_tokens = models.BigIntegerField(default=DEFAULT_FREE_TOKENS, db_column='platform_included_tokens')
    used_tokens = models.BigIntegerField(default=0, db_column='platform_used_tokens')
    # Sibling managed-key counters. These columns exist in the DB as NOT NULL,
    # so without these fields every INSERT on this table fails with
    # "Cannot insert NULL into column 'managed_included_tokens'". Kept separate
    # from platform_* since they track a different key source; default to 0
    # until a managed key is purchased.
    managed_included_tokens = models.BigIntegerField(default=0)
    managed_used_tokens = models.BigIntegerField(default=0)
    # User-set cap for BYOK spending (0 = no limit). Reaching it stops the agent
    # until the cap is raised or removed (resolve_for_call raises ByokCapReached).
    byok_token_limit = models.BigIntegerField(default=0)
    # Which token pool to draw from when both free and managed are available.
    # 'managed' is the default (managed key takes priority, saves free tokens).
    # 'none' = company has explicitly disabled all LLM calls for this agent.
    preferred_pool = models.CharField(
        max_length=10,
        choices=[
            ('free',    'Free Platform Tokens'),
            ('managed', 'Managed Key Tokens'),
            ('byok',    'BYOK Key'),
            ('none',    'Disabled (no key)'),
        ],
        default='managed',
        blank=True,
        null=True,
    )
    byok_tokens_info = models.BigIntegerField(
        default=0,
        help_text='Info-only counter of tokens spent via BYOK (not billable).',
    )
    # Free tokens used on `day_date` (UTC), for the daily cap (AdminPricingConfig.daily_free_tokens, 27 Nov 2026).
    day_used_tokens = models.BigIntegerField(default=0)
    day_date = models.DateField(null=True, blank=True)
    # Notification dedup flags — reset to False when quota is reset/topped-up
    notified_80pct = models.BooleanField(default=False)
    notified_90pct = models.BooleanField(default=False)
    notified_100pct = models.BooleanField(default=False)
    # Same flags for the managed key token pool
    managed_notified_80pct = models.BooleanField(default=False)
    managed_notified_90pct = models.BooleanField(default=False)
    managed_notified_100pct = models.BooleanField(default=False)
    # Same flags for BYOK soft-cap notifications (only fire when byok_token_limit > 0)
    byok_notified_80pct = models.BooleanField(default=False)
    byok_notified_90pct = models.BooleanField(default=False)
    byok_notified_100pct = models.BooleanField(default=False)
    # NOT auto_now_add: that stamped row-creation time and silently ignored
    # every assignment, so a quota that had never reset still reported a
    # "last reset". Null means genuinely never reset; the reset paths set it.
    last_reset_at = models.DateTimeField(null=True, blank=True)
    # Weekly auto-reset: tokens reset every 7 days when a renewal key is active.
    # Set to None when the key has no renewal (one-time).
    next_reset_at = models.DateTimeField(
        null=True, blank=True,
        help_text='Next weekly token reset timestamp. Null = no recurring reset.',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ['company', 'agent_name']
        indexes = [
            models.Index(fields=['company', 'agent_name']),
            models.Index(fields=['next_reset_at']),
        ]
        verbose_name = 'Agent Token Quota'
        verbose_name_plural = 'Agent Token Quotas'

    def __str__(self):
        return f"{self.company.name} / {self.agent_name}: {self.used_tokens}/{self.included_tokens}"

    @property
    def remaining(self) -> int:
        return max(0, self.included_tokens - self.used_tokens)

    @property
    def is_exhausted(self) -> bool:
        return self.used_tokens >= self.included_tokens


class StripeWebhookEvent(models.Model):
    """One row per Stripe webhook event we have already processed.

    Stripe guarantees *at-least-once* delivery and retries a failed endpoint for
    up to three days, so the same event id routinely arrives more than once. The
    handlers are not all naturally idempotent — `invoice.paid`, for instance,
    moves a billing period forward — so replays must be dropped at the door.

    `event_id` is unique: the insert itself is the lock. A duplicate raises
    IntegrityError, which the webhook view treats as "already handled, ack it".
    """
    event_id = models.CharField(
        max_length=255, unique=True, db_index=True,
        help_text="Stripe's `evt_...` id. Unique — this is the dedup key.",
    )
    event_type = models.CharField(max_length=100, blank=True, default='')
    # Set once the handler returns cleanly. A row with processed_at=NULL means we
    # started but crashed partway, which is worth seeing when reconciling.
    processed_at = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-received_at']
        verbose_name = 'Stripe Webhook Event'
        verbose_name_plural = 'Stripe Webhook Events'

    def __str__(self):
        return f"{self.event_id} ({self.event_type})"


class WeeklyResetLog(models.Model):
    """One row per weekly managed-token reset for a (company, agent).

    Written by core.api_key_service._apply_weekly_reset_if_due each time a
    renewal key's used-token counter is zeroed on its 7-day cycle. Gives admins
    a queryable history of when each company's agent quota reset, how much was
    used that week, and the limit/next-reset it rolled into.
    """
    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='weekly_reset_logs')
    agent_name = AgentSlugField(max_length=50, choices=get_agent_choices)
    # When the reset happened.
    reset_at = models.DateTimeField(default=timezone.now, db_index=True)
    # Managed tokens the company had used that week, captured just before the
    # counter was zeroed.
    tokens_used_before_reset = models.BigIntegerField(default=0)
    # The included (weekly) limit the counter was reset to.
    new_included_limit = models.BigIntegerField(default=0)
    # When the next reset is scheduled (7 days later).
    next_reset_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-reset_at']
        indexes = [
            models.Index(fields=['company', 'agent_name', '-reset_at']),
        ]
        verbose_name = 'Weekly Reset Log'
        verbose_name_plural = 'Weekly Reset Logs'

    def __str__(self):
        return f"{self.company_id}/{self.agent_name} reset @ {self.reset_at:%Y-%m-%d %H:%M} (used {self.tokens_used_before_reset})"


class KeyEventLog(models.Model):
    """Append-only history of managed-key lifecycle events.

    CompanyAPIKey holds ONE row per (company, agent) that is overwritten on
    every assign/renew — so `valid_until` only ever describes the current key
    and each previous expiry date is lost the moment a new one is issued. That
    made questions like "when did it expire last time, and when was it renewed"
    unanswerable. Each event is recorded here instead, and rows are never
    updated, so the timeline survives any number of re-issues.

    Related: [[WeeklyResetLog]] does the same for token resets.
    """
    EVENT_CHOICES = [
        ('assigned', 'Key Assigned'),
        ('renewed',  'Key Renewed'),
        ('expired',  'Key Expired'),
        ('revoked',  'Key Revoked'),
    ]

    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='key_events')
    agent_name = AgentSlugField(max_length=50, choices=get_agent_choices)
    # The key this event refers to. SET_NULL so history outlives key deletion.
    key = models.ForeignKey(
        'CompanyAPIKey', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='events',
    )
    event = models.CharField(max_length=20, choices=EVENT_CHOICES, db_index=True)
    occurred_at = models.DateTimeField(default=timezone.now, db_index=True)
    provider = models.CharField(max_length=20, blank=True, null=True)
    # Snapshot of the key's terms AT THIS EVENT — the live key row will change.
    valid_until = models.DateTimeField(null=True, blank=True)
    tokens_per_period = models.BigIntegerField(default=0)
    renewal_period = models.CharField(max_length=20, blank=True, null=True)
    # Who caused it: an admin for assign/renew/revoke, empty for auto-expiry.
    actor = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='key_events_caused',
    )
    note = models.CharField(max_length=255, blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-occurred_at']
        indexes = [
            models.Index(fields=['company', 'agent_name', '-occurred_at']),
        ]
        verbose_name = 'Key Event Log'
        verbose_name_plural = 'Key Event Logs'

    def __str__(self):
        return f"{self.company_id}/{self.agent_name} {self.event} @ {self.occurred_at:%Y-%m-%d %H:%M}"


class AgentProviderUsage(models.Model):
    """Per-provider token usage for one (company, agent) quota row.

    One row per provider that has ever been called — created on first use.
    Works for any provider in PROVIDER_CHOICES without schema changes.
    """
    quota = models.ForeignKey(
        AgentTokenQuota, on_delete=models.CASCADE, related_name='provider_usage'
    )
    provider = models.CharField(max_length=20, choices=PROVIDER_CHOICES)
    used_tokens = models.BigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ['quota', 'provider']

    def __str__(self):
        return f"{self.quota} / {self.provider}: {self.used_tokens}"


class SentAlert(models.Model):
    """An alert to the people who run the site that has gone out, so it goes once (22 Nov 2026).

    `key` names it and its period ('ai-budget:2026-11:80', 'ai-spike:2026-11-19'). Written by whichever worker sends
    first; the unique key makes a second worker's write fail, so it doesn't send again. The in-memory cache can't do
    this: each process has its own."""
    key = models.CharField(max_length=120, unique=True)
    sent_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.key


class KeyRequest(models.Model):
    """User → superadmin request to be assigned a managed key for an agent."""
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('payment_pending', 'Payment Pending'),
        ('payment_received', 'Payment Received'),
        ('key_assigned', 'Key Assigned'),
        ('approved', 'Approved'),       # legacy: direct assign without payment flow
        ('rejected', 'Rejected'),
        ('revoked', 'Revoked'),
    ]

    DURATION_CHOICES = [
        ('monthly', 'Monthly'),
        ('yearly',  'Yearly'),
    ]

    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='key_requests')
    requested_by = models.ForeignKey(CompanyUser, on_delete=models.SET_NULL, null=True, blank=True, related_name='key_requests')
    agent_name = AgentSlugField(max_length=50, choices=get_agent_choices)
    provider = models.CharField(max_length=20, choices=PROVIDER_CHOICES, default='openai')
    note = models.TextField(blank=True)
    # Company specifies how long they want the key (monthly / yearly).
    # Admin uses this to calculate price and set valid_until when assigning.
    preferred_duration = models.CharField(
        max_length=10, choices=DURATION_CHOICES, default='monthly',
        help_text='Duration company is requesting: monthly or yearly.',
    )
    is_renewal = models.BooleanField(default=False, help_text='True when this request is a renewal of an expired key.')
    key_cost_snapshot = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    service_charge_snapshot = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    discount_pct_snapshot = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    preferred_duration = models.CharField(max_length=10, default='monthly')
    is_renewal = models.BooleanField(default=False)
    amount_paid = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    linked_key_id = models.BigIntegerField(null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    stripe_session_id = models.CharField(max_length=255, null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    resolved_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='resolved_key_requests',
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    admin_note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['company', 'status']),
            models.Index(fields=['status', '-created_at']),
        ]

    def __str__(self):
        return f"{self.company.name} / {self.agent_name} / {self.status}"


class AdminPricingConfig(models.Model):
    """Superadmin-editable per-agent pricing + default free quota.

    Snapshot-style: pricing applies going forward; existing subscriptions
    should snapshot the numbers they were sold at.
    """
    agent_name = AgentSlugField(max_length=50, choices=get_agent_choices, unique=True)
    # Pricing label shown on admin pricing page as "per month"
    monthly_flat_usd = models.DecimalField(
        max_digits=10, decimal_places=2, default=0,
        help_text='Key cost per month (shown as "/month" on pricing page).',
    )
    service_charge_usd = models.DecimalField(
        max_digits=10, decimal_places=2, default=0,
        help_text='Platform service fee added on top of provider cost (managed mode).',
    )
    free_tokens_on_purchase = models.BigIntegerField(
        default=DEFAULT_FREE_TOKENS,
        help_text='Free tokens granted when a company purchases this agent '
                  '(NOT on signup). Superadmin can change this per agent.',
    )
    managed_key_tokens = models.BigIntegerField(
        default=0,
        help_text='Default tokens per weekly reset cycle when admin assigns a managed key.',
    )
    # A company could use its whole free allowance in one day (27 Nov 2026): at most this many free tokens a day
    # per company on this agent, the day in UTC. 0 = no daily limit. A company's own key is never limited by it.
    daily_free_tokens = models.BigIntegerField(
        default=0,
        help_text='Most free tokens one company may use on this agent in a day (UTC). 0 = no daily limit.',
    )
    # Monthly discount percentage — e.g. 10 means 10% off the monthly price
    monthly_discount_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=0,
        help_text='Discount % on monthly plan (0 = no discount, 10 = 10% off, max 100).',
    )
    # Yearly discount percentage — e.g. 20 means 20% off the annual price (monthly × 12)
    yearly_discount_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=0,
        help_text='Discount % on yearly plan (0 = no discount, 20 = 20% off, max 100).',
    )
    updated_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='pricing_updates',
    )
    updated_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Admin Pricing Config'
        verbose_name_plural = 'Admin Pricing Configs'

    def get_agent_name_display(self):
        """Human label, resolved from the Agent table (see the equivalent
        override on CompanyModulePurchase for why this isn't Django's default)."""
        agent = Agent.objects.filter(slug=self.agent_name).only('name').first()
        if agent:
            return agent.name
        return (self.agent_name or '').replace('_', ' ').title()

    def __str__(self):
        return f"{self.get_agent_name_display()} — ${self.monthly_flat_usd}/mo"


class PlatformAPIKey(models.Model):
    """Platform-wide default LLM key per provider.

    One row per provider (openai / claude / gemini / grok). Used automatically
    as the "free tokens" key for every company — the company's AgentTokenQuota
    decrements as calls are made, and when it hits zero the company is
    hard-blocked until they add BYOK or admin grants a per-company override
    (CompanyAPIKey with mode='managed').

    Resolver order:
      1. Company BYOK (no quota)
      2. Company-specific managed override (if assigned)
      3. Platform key for this agent's provider (default path)
      4. Hard block
    """
    STATUS_CHOICES = [
        ('active', 'Active'),
        ('revoked', 'Revoked'),
    ]
    provider = models.CharField(max_length=20, choices=PROVIDER_CHOICES, unique=True)
    encrypted_key = models.TextField(help_text='Fernet-encrypted provider key')
    key_prefix = models.CharField(max_length=8, blank=True)
    key_suffix = models.CharField(max_length=8, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='active')
    updated_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='platform_key_updates',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Platform API Key'
        verbose_name_plural = 'Platform API Keys'

    def __str__(self):
        return f"Platform {self.get_provider_display()} ({self.status})"

    def get_plaintext_key(self) -> str:
        from core.crypto_utils import decrypt_secret
        return decrypt_secret(self.encrypted_key)

    def set_plaintext_key(self, plaintext: str) -> None:
        from core.crypto_utils import encrypt_secret
        self.encrypted_key = encrypt_secret(plaintext)
        self.key_prefix = plaintext[:4] if plaintext else ''
        self.key_suffix = plaintext[-4:] if plaintext and len(plaintext) > 4 else ''

    @property
    def masked_display(self) -> str:
        if not self.key_prefix and not self.key_suffix:
            return ''
        return f"{self.key_prefix}{'*' * 8}{self.key_suffix}"


class AgentPlan(models.Model):
    """A subscription plan an admin defines for an agent, that companies pick
    from when buying it.

    An agent has AT MOST TWO plans: one monthly and one yearly. That limit is a
    consequence of how Stripe bills — a subscription recurs on its `interval` and
    runs until cancelled, so "how many days" is no longer something the customer
    buys. Several monthly plans at different `duration_days` would be the same
    subscription at different prices, with labels that misdescribe the charge.

    To change what an agent costs, edit the plan's price. `sync_agent_plans_to_stripe`
    then mints a new Stripe Price and archives the old one (Prices are immutable in
    Stripe), moves existing subscribers onto the new Price effective at their next
    renewal, and notifies them. Nobody is charged mid-cycle.

    The limit is enforced by a uniqueness constraint on (agent_name,
    billing_interval) conditional on is_active. Superseded plans are DEACTIVATED,
    never deleted — a switched-off row may still own the Stripe Price a live
    subscription bills against.

    Admin manages these in the "Agent Plans" tab; companies see the active ones on
    the module card.
    """
    agent_name = AgentSlugField(max_length=50, choices=get_agent_choices, db_index=True)
    # Optional override for the auto-derived "Monthly"/"Yearly" label.
    label = models.CharField(max_length=80, blank=True, default='')
    # Legacy. Pre-subscription, this was the length of a one-time purchase and it
    # drove both access expiry and the label. Stripe subscriptions ignore it: the
    # period comes from Stripe and the label from billing_interval. Kept non-null
    # for the old one-time rows, and auto-derived (30/365) for new plans.
    duration_days = models.PositiveIntegerField(
        default=30,
        help_text='Legacy one-time-purchase length. Ignored for Stripe subscriptions.',
    )
    billing_interval = models.CharField(max_length=10, default='month',
                                        choices=[('month', 'Monthly'), ('year', 'Yearly')],
                                        help_text='Stripe billing interval for recurring subscriptions.')
    price_usd = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    is_active = models.BooleanField(default=True, help_text='Only active plans are shown to companies.')
    sort_order = models.PositiveIntegerField(default=0)
    # Stripe product/price references, one pair per Stripe mode (core/stripe_mode.py). Test mode and live mode are
    # separate object spaces, so a plan has a Price in each. The first pair predates live mode and holds test ids.
    stripe_product_id = models.CharField(max_length=255, null=True, blank=True,
                                          help_text="Stripe TEST-mode Product ID (auto-synced)")
    stripe_price_id = models.CharField(max_length=255, null=True, blank=True,
                                        help_text="Stripe TEST-mode Price ID (auto-synced)")
    stripe_live_product_id = models.CharField(max_length=255, null=True, blank=True,
                                               help_text="Stripe LIVE-mode Product ID (auto-synced)")
    stripe_live_price_id = models.CharField(max_length=255, null=True, blank=True,
                                             help_text="Stripe LIVE-mode Price ID (auto-synced)")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def stripe_ids(self, mode):
        """(product_id, price_id) in Stripe mode 'test' or 'live'."""
        if mode == 'live':
            return self.stripe_live_product_id, self.stripe_live_price_id
        return self.stripe_product_id, self.stripe_price_id

    def set_stripe_ids(self, mode, product_id, price_id):
        """Set the pair for `mode`; returns the field names, for save(update_fields=...)."""
        if mode == 'live':
            self.stripe_live_product_id, self.stripe_live_price_id = product_id, price_id
            return ['stripe_live_product_id', 'stripe_live_price_id']
        self.stripe_product_id, self.stripe_price_id = product_id, price_id
        return ['stripe_product_id', 'stripe_price_id']

    class Meta:
        ordering = ['agent_name', 'sort_order', 'duration_days']
        indexes = [models.Index(fields=['agent_name', 'is_active'])]
        # The "one monthly, one yearly" rule above was documented but never
        # enforced, so it held only as long as every writer behaved. It did not:
        # concurrent saves and direct shell writes produced duplicates, each of
        # which minted its own Stripe Price (one agent reached seven).
        #
        # Conditional on is_active so deactivated plans stay as history — a losing
        # row may still own the Stripe Price a live subscription bills against, so
        # it must never be deleted, only switched off.
        constraints = [
            models.UniqueConstraint(
                fields=['agent_name', 'billing_interval'],
                condition=models.Q(is_active=True),
                name='uniq_active_plan_per_agent_interval',
            ),
        ]
        verbose_name = 'Agent Plan'
        verbose_name_plural = 'Agent Plans'

    def __str__(self):
        return f"{self.agent_name}: {self.duration_days}d / ${self.price_usd}"

    @property
    def display_label(self) -> str:
        """Customer-facing name for the plan.

        Derived from `billing_interval`, NOT `duration_days`. Stripe bills on the
        interval and nothing else, so labelling a plan by its duration produced
        labels that lied — a "6 months" plan with interval=month charged its full
        price every month, forever.
        """
        if self.label:
            return self.label
        return 'Yearly' if self.billing_interval == 'year' else 'Monthly'


# Per-agent default provider — which PlatformAPIKey to use as the fallback.
# Matches what each agent's existing _call_llm uses today, so the resolver
# returns a key the agent actually knows how to consume. Superadmin can make
# this DB-configurable in a later iteration if a company needs a different
# provider for a specific agent.
# Now resolved per-agent from Agent.default_provider (see _AgentDefaultProvider),
# so a new agent brings its own provider with it instead of needing this map
# edited in lockstep.
AGENT_DEFAULT_PROVIDER = _AgentDefaultProvider()


class PersonalCalendar(models.Model):
    """A person's own Google or Outlook calendar, connected by them (24 Nov 2026, core/personal_calendars.py).

    The agents checked only the meetings they booked, so a person's real diary (a dentist at 11, a client call made
    outside the product) never counted, and nothing the agents booked reached that diary either. Connected, its busy
    times (times only) count in every agent's clash check, and the meetings the agents book for the person are put
    in it. One per employee login: the identity the shared calendar uses."""
    PROVIDER_CHOICES = [('google', 'Google Calendar'), ('microsoft', 'Outlook / Microsoft 365')]

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='personal_calendar')
    company = models.ForeignKey('Company', on_delete=models.CASCADE, related_name='personal_calendars')
    provider = models.CharField(max_length=12, choices=PROVIDER_CHOICES)
    account_email = models.CharField(max_length=254, blank=True, default='')
    refresh_token = models.TextField(help_text='Encrypted (core.crypto_utils), as the CRM passwords are.')
    read_busy = models.BooleanField(default=True, help_text='Its busy times count in clash checks.')
    push_events = models.BooleanField(default=True, help_text="Meetings the agents book go into it.")
    connected_at = models.DateTimeField(auto_now_add=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=500, blank=True, default='')
    #: Set while a sync runs, so the 15-minute job and "Sync now" never write the same events twice.
    sync_started_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        app_label = 'core'


class PersonalCalendarEvent(models.Model):
    """An event the platform put in a personal calendar, for a booking (a CalendarBlock's source and source_id): so
    it is moved or removed with the booking, and not read back as busy time."""
    calendar = models.ForeignKey(PersonalCalendar, on_delete=models.CASCADE, related_name='events')
    block_source = models.CharField(max_length=20)
    block_source_id = models.PositiveBigIntegerField()
    external_id = models.CharField(max_length=255)
    state = models.CharField(max_length=300, blank=True, default='', help_text='start|end|title as last written.')

    class Meta:
        app_label = 'core'
        constraints = [models.UniqueConstraint(fields=['calendar', 'block_source', 'block_source_id'],
                                               name='personal_event_unique')]


class SystemBackup(models.Model):
    """One whole-system backup the super admin made: the database and the uploaded files in one zip (core.backups).
    The zip is in BACKUP_ROOT; this row says how far it got, so the admin page can show it and hand it out."""
    STATUS_CHOICES = [
        ('running', 'Running'),
        ('done', 'Done'),
        ('failed', 'Failed'),
    ]

    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='running')
    file_name = models.CharField(max_length=255, blank=True)
    size_bytes = models.BigIntegerField(default=0)
    # What went in: {"records": n, "files": n, "models": {"ai_sdr_agent.sdrlead": n, ...}}
    summary = models.JSONField(default=dict, blank=True)
    error = models.TextField(blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='system_backups')
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Backup {self.pk} ({self.status})"


class DemoSnapshot(models.Model):
    """A demo company kept for the super admin's Test data page (core/demo_data.py, 27 Nov 2026): every row that
    belongs to it, secrets blanked, zlib-compressed JSON. Part of the platform's setup: the sweep keeps it."""
    key = models.SlugField(max_length=40, unique=True)
    label = models.CharField(max_length=200)
    company_pk = models.IntegerField(help_text='The company id the rows were taken with; loading keeps it.')
    company_name = models.CharField(max_length=255)
    data = models.BinaryField()
    rows = models.IntegerField(default=0)
    made_at = models.DateTimeField()
    # While loaded: the one password every login of the company was given (encrypted), and when.
    password = models.TextField(blank=True, default='')
    loaded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Demo snapshot'

    def __str__(self):
        return f'{self.key}: {self.company_name} ({self.rows} rows)'


class DemoDataRun(models.Model):
    """One press of Add or Remove on the Test data page, done in the background; the page polls it."""
    ACTION_CHOICES = [('load', 'Add test data'), ('remove', 'Remove test data')]
    STATUS_CHOICES = [('queued', 'Queued'), ('running', 'Running'), ('done', 'Done'), ('failed', 'Failed')]
    action = models.CharField(max_length=10, choices=ACTION_CHOICES)
    keys = models.JSONField(default=list, blank=True, help_text='Snapshot keys; empty = all.')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='queued')
    done_rows = models.IntegerField(default=0)
    total_rows = models.IntegerField(default=0)
    step = models.CharField(max_length=200, blank=True, default='')
    error = models.TextField(blank=True, default='')
    started_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Demo data run'
