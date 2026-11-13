from django.contrib.auth.forms import BaseUserCreationForm

from .models import User


# Not UserCreationForm: User stores usernames lowercased, so the model's unique check already rejects case variants
# without UserCreationForm's extra query.
class SignUpForm(BaseUserCreationForm[User]):
    class Meta(BaseUserCreationForm.Meta):
        model = User
        fields = ('username', 'email')
